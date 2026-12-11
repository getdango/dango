"""dango/ingestion/waiting_packages.py

What dlt's next `load()` does to each table, read from every package waiting on disk.

dlt loads every normalized package that waits, oldest load id first, an earlier failed or
interrupted run's included, whatever the current run selects. For a replace table the last package
that writes its table chain (the root table and its nested tables) decides what the chain holds:
dlt copies the whole chain from staging at the end of each package, so a nested table that package
does not write ends empty. A table in a package's `truncated_tables` or `dropped_tables` (a dlt
`refresh` mode) is emptied there.

- `read_load_plan()`: the rows each table gets once every waiting package is loaded. Rows come from
  dlt's normalize metrics for the packages this normalize step made and from the job files for the
  others (`job_has_rows()`), so a package an earlier process normalized (one left by 1.0.14
  included) is read the same way.
- `load_refusal()`: why the load must not run (a table with rows would end empty, or what it would
  hold cannot be read), with the ways on, or None. Covers the tables the run selects (as before)
  and every other table a waiting package rewrites.
- `job_has_rows()`: whether one job file holds a row, without parsing its values: dlt writes the
  `insert_values` `;` footer only after a row, and an empty replace job is an empty file.

Reads the local pipeline only. Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

import gzip
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import IO, Any

from dango.ingestion.empty_guard import truncate_message
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["LoadPlan", "job_has_rows", "load_refusal", "read_load_plan"]

_JSON_LINES = frozenset({"jsonl", "typed-jsonl"})
_NO_ROWS_FORMATS = frozenset({"sql"})  # dlt's follow-up statements (staging copy, merge): no rows
_HEADER_LIMIT = 1 << 20  # an insert_values header is one line of column names


def _open_text(path: str) -> IO[str]:
    with open(path, "rb") as raw:
        magic = raw.read(2)
    if magic == b"\x1f\x8b":
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, encoding="utf-8")


def _insert_values_has_rows(path: str) -> bool:
    """dlt's header is `INSERT INTO {}(<columns>)` and `VALUES` lines; a row follows only if written."""
    with _open_text(path) as text:
        header = text.readline(_HEADER_LIMIT)
        if not header:
            return False
        if not header.startswith("INSERT INTO") or not header.endswith("\n"):
            raise ValueError("not an insert_values header")
        line = text.readline(_HEADER_LIMIT)
        if line.strip() == "VALUES":
            line = text.readline(_HEADER_LIMIT)
        return bool(line.strip())


def _json_lines_have_rows(path: str) -> bool:
    with _open_text(path) as text:
        for line in text:
            stripped = line.strip()
            if stripped and stripped != "[]":
                return True
    return False


def _parquet_has_rows(path: str) -> bool:
    import duckdb

    con = duckdb.connect()
    try:
        row = con.execute(
            "SELECT coalesce(sum(num_rows), 0) FROM parquet_file_metadata(?)", [path]
        ).fetchone()
        return bool(row and row[0])
    finally:
        con.close()


def _csv_has_rows(path: str) -> bool | None:
    # dlt writes a header unless the user's config sets include_header=false,
    # so a single line is either a header alone or one row: unknown.
    lines = 0
    with _open_text(path) as text:
        for line in text:
            if line.strip():
                lines += 1
                if lines == 2:
                    return True
    return None if lines else False


def job_has_rows(path: str, file_format: str) -> bool | None:
    """Whether the job file at *path* holds at least one row; None when it cannot be told."""
    try:
        if file_format == "insert_values":
            return _insert_values_has_rows(path)
        if file_format in _JSON_LINES:
            return _json_lines_have_rows(path)
        if file_format == "parquet":
            return _parquet_has_rows(path)
        if file_format == "csv":
            return _csv_has_rows(path)
    except Exception as exc:
        logger.debug("job_file_unreadable", file_format=file_format, error_type=type(exc).__name__)
    return None


def package_table_rows(info: Any, known: Mapping[str, int] | None = None) -> dict[str, int | None]:
    """Rows of each (non-dlt) table one package writes: a count, 1 for "some", or None (unknown).

    *known* holds dlt's normalize counts for the package, when this process made them.
    """
    rows: dict[str, int | None] = {}
    for state, jobs in info.jobs.items():
        if state == "failed_jobs":
            continue
        for job in jobs:
            parsed = job.job_file_info
            table = parsed.table_name
            if table.startswith("_dlt") or parsed.file_format in _NO_ROWS_FORMATS:
                continue
            if known is not None:
                count: int | None = int(known.get(table, 0))
            else:
                has = job_has_rows(job.file_path, parsed.file_format)
                count = None if has is None else int(has)
            before = rows.get(table, 0)
            rows[table] = None if count is None or before is None else before + count
    return rows


def _rows_by_package(norm_info: Any) -> dict[str, dict[str, int]]:
    """Rows per table of each package one normalize step made (empty when dlt cannot say)."""
    counts: dict[str, dict[str, int]] = {}
    if norm_info is None:
        return counts
    try:
        for load_id, steps in norm_info.metrics.items():
            tables = counts.setdefault(str(load_id), {})
            for step in steps:
                for table, metrics in step["table_metrics"].items():
                    tables[table] = tables.get(table, 0) + int(metrics.items_count)
    except Exception as exc:
        logger.debug("normalize_metrics_unreadable", error_type=type(exc).__name__)
        return {}
    return counts


def _run_counts(norm_info: Any) -> dict[str, int]:
    """This normalize step's rows per table, all its packages together (empty when unknown)."""
    try:
        return {
            str(name): int(count)
            for name, count in norm_info.row_counts.items()
            if not str(name).startswith("_dlt")
        }
    except Exception as exc:
        logger.debug("normalize_counts_unreadable", error_type=type(exc).__name__)
        return {}


def _root(parents: Mapping[str, str], table: str) -> str:
    seen = {table}
    while table in parents and parents[table] not in seen:
        table = parents[table]
        seen.add(table)
    return table


@dataclass
class LoadPlan:
    """What loading every waiting normalized package does, table by table.

    *after* maps a table to the rows it holds once loaded (0: emptied; None: cannot be told); a table
    no package changes is absent. *writer* is the resource of the package that decides a table.
    *run_counts* are this run's normalize counts (`row_counts`), used as before for a selected
    table no package is known to decide. *unreadable* is True when the waiting packages could not
    be listed or read.
    """

    after: dict[str, int | None] = field(default_factory=dict)
    run_counts: dict[str, int] = field(default_factory=dict)
    writer: dict[str, str] = field(default_factory=dict)
    rewrites_replace: bool = False
    unreadable: bool = False

    @property
    def needs_guard(self) -> bool:
        """True when a waiting package empties or rewrites a table (or that cannot be told)."""
        return self.rewrites_replace or self.unreadable


def _emptied_by_refresh(state: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for key in ("dropped_tables", "truncated_tables"):
        for table in state.get(key) or ():
            names.add(table["name"] if isinstance(table, Mapping) else str(table))
    return names


def read_load_plan(pipeline: Any, norm_info: Any = None, tables: Iterable[str] = ()) -> LoadPlan:
    """The rows each table holds once dlt has loaded every waiting normalized package.

    *norm_info* is this run's normalize step (its counts are used for its packages); *tables* are
    the warehouse's tables, so a nested table of a rewritten chain counts even when no package
    names it. Never raises: a listing or package that cannot be read makes the plan unreadable.
    """
    plan = LoadPlan(run_counts=_run_counts(norm_info))
    known = _rows_by_package(norm_info)
    parents: dict[str, str] = {}
    names = set(tables)
    try:
        load_ids = sorted(pipeline.list_normalized_load_packages())
        for load_id in load_ids:
            info = pipeline.get_load_package_info(load_id)
            schema_tables = info.schema.tables
            for name, table in schema_tables.items():
                names.add(name)
                if table.get("parent"):
                    parents[name] = table["parent"]
            for name in _emptied_by_refresh(pipeline.get_load_package_state(load_id)):
                if not name.startswith("_dlt"):
                    plan.after[name] = 0
                    plan.writer[name] = _resource(schema_tables, parents, name)
                    plan.rewrites_replace = True
            rows = package_table_rows(info, known.get(load_id))
            replaced = {
                _root(parents, name)
                for name in rows
                if schema_tables.get(_root(parents, name), {}).get("write_disposition") == "replace"
            }
            plan.rewrites_replace = plan.rewrites_replace or bool(replaced)
            for name in names:
                if _root(parents, name) in replaced and not name.startswith("_dlt"):
                    plan.after[name] = rows.get(name, 0)
                    plan.writer[name] = _resource(schema_tables, parents, name)
            for name, count in rows.items():
                if _root(parents, name) in replaced:
                    continue
                if count is None:
                    if plan.after.get(name, 1) == 0:
                        plan.after[name] = None  # rows after an emptying may or may not come
                elif count > 0:
                    plan.after[name] = count
    except Exception as exc:
        logger.debug("waiting_packages_unreadable", error_type=type(exc).__name__)
        plan = LoadPlan(run_counts=plan.run_counts, unreadable=True)
    return plan


def _resource(schema_tables: Mapping[str, Any], parents: Mapping[str, str], name: str) -> str:
    root = _root(parents, name)
    return str(schema_tables.get(root, {}).get("resource") or root)


def _listed(items: Iterable[tuple[str, int]]) -> str:
    return "\n  - ".join(f"{name}: {count:,} rows → 0 rows" for name, count in items)


def waiting_message(source_name: str, emptied: list[tuple[str, int]], resources: list[str]) -> str:
    """Refusal text when data an earlier sync left waiting would empty tables this run does not select."""
    return (
        f"An earlier sync of {source_name} that did not finish left data waiting to load that "
        f"would empty {len(emptied)} table(s) this sync does not select:\n  - {_listed(emptied)}\n"
        f"Nothing was loaded. Ways on:\n"
        f"  - Sync {source_name} with {', '.join(resources)} selected (add it back to the "
        f"source's `resources:` in .dango/sources.yml if it was left out): its new rows replace "
        f"the waiting data.\n"
        f"  - Run `dango sync {source_name} --full-refresh`: it discards the waiting data and "
        f"reloads the source. Use this too if the waiting data fails to load every time.\n"
        f"  - Accept the empty table(s): dango sync {source_name} --allow-empty-replace"
    )


def unknown_message(source_name: str, tables: list[str]) -> str:
    """Refusal text when what the waiting data would leave in a table cannot be read."""
    what = (
        f"what loading it would leave in {', '.join(tables)}"
        if tables
        else "the data waiting to load"
    )
    return (
        f"Could not read {what} (data an earlier sync of {source_name} left waiting), so nothing "
        f"was loaded: it could empty a table that has rows. Ways on:\n"
        f"  - Run the sync again: a passing read error (a busy or locked file) clears.\n"
        f"  - Run `dango sync {source_name} --full-refresh`: it discards the waiting data and "
        f"reloads the source. Use this too if the waiting data fails to load every time.\n"
        f"  - Load it as it is: dango sync {source_name} --allow-empty-replace"
    )


def load_refusal(
    plan: LoadPlan, source_name: str, pre_counts: Mapping[str, int], protected: set[str]
) -> str | None:
    """Why loading every waiting package must not run, or None.

    *pre_counts* are the warehouse's rows per table; *protected* the replace tables this run selects
    (`replace_protected_tables()`), which are refused as before when they would get no rows. Any
    other table with rows that a waiting package would empty is refused too.
    """
    selected = [
        (name, rows)
        for name, rows in pre_counts.items()
        if rows > 0
        and name in protected
        and (plan.after[name] if name in plan.after else plan.run_counts.get(name, 0)) == 0
    ]
    earlier = [
        (name, rows)
        for name, rows in pre_counts.items()
        if rows > 0 and name not in protected and name in plan.after and plan.after[name] == 0
    ]
    unknown = sorted(
        name
        for name, rows in pre_counts.items()
        if rows > 0 and name in plan.after and plan.after[name] is None
    )
    parts = []
    if selected:
        parts.append(truncate_message(source_name, selected))
    if plan.unreadable:
        # only this run's own counts are known: waiting data may empty any table with rows
        if any(pre_counts.values()):
            parts.append(unknown_message(source_name, []))
        return "\n".join(parts) or None
    if earlier:
        resources = sorted({plan.writer.get(name, name) for name, _rows in earlier})
        parts.append(waiting_message(source_name, earlier, resources))
    if unknown:
        parts.append(unknown_message(source_name, unknown))
    return "\n".join(parts) or None
