"""dango/ingestion/shared_dataset.py

Sources can load into one dataset (a `dlt_native` `dataset_name`). A staged `--full-refresh`, and the
full refresh of a file source, drop or empty tables of that dataset, so they are refused when another
source may write one of those tables, when Dango cannot tell which tables it writes, or when a table
already there is not in the refreshing source's own record. Local code: runs on Windows, macOS and
Linux.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from itertools import combinations
from pathlib import Path

import duckdb

from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.source_datasets import FILE_SOURCES, pipeline_name_of, schemas_of
from dango.ingestion.pipeline_cleanup import made_by_project
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["recorded_tables", "shared_dataset_refusal", "shared_dataset_warnings"]

_OWN_DATASET = "Give each source its own dataset (dataset_name on a dlt_native source)"


def recorded_tables(project_root: Path, source: DataSource) -> set[str] | None:
    """The tables *source* is known to write, case-folded (None: unknown).

    A file source writes the table named after it. A dlt source: the tables in the schemas dlt keeps
    in its local pipeline directory, only when that directory was created in this project folder.
    dlt's own `_dlt_*` tables do not count, and a record with no other table is unknown.
    """
    if source.type in FILE_SOURCES:
        return {source.name.casefold()}
    try:
        # Lazy import: dlt_runner imports this module at its own top level
        from dango.ingestion.dlt_runner import _checked_pipeline_dir

        folder = _checked_pipeline_dir(str(pipeline_name_of(source)))
        if not made_by_project(folder, project_root):
            return None
        tables: set[str] = set()
        for path in (folder / "schemas").glob("*.schema.json"):
            schema = json.loads(path.read_text(encoding="utf-8"))
            tables.update(str(name).casefold() for name in schema["tables"])
    except Exception as exc:
        logger.debug("shared_dataset_record_unreadable", error_type=type(exc).__name__)
        return None
    return {name for name in tables if not name.startswith("_dlt_")} or None


def _query(duckdb_path: Path, sql: str, params: list[str]) -> list[tuple]:
    conn = duckdb.connect(str(duckdb_path), config={"access_mode": "read_only"})
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _present_tables(duckdb_path: Path, dataset: str) -> set[str]:
    """The tables of *dataset* in the warehouse, case-folded."""
    if not duckdb_path.exists():
        return set()
    sql = "SELECT table_name FROM information_schema.tables WHERE lower(table_schema) = lower(?)"
    return {str(name).casefold() for (name,) in _query(duckdb_path, sql, [dataset])}


def _own_tables(project_root: Path, duckdb_path: Path, source: DataSource) -> set[str]:
    """The tables Dango has on record as written by *source*, the one being refreshed.

    A file source counts its table only once its load history has a row for it.
    """
    if source.type not in FILE_SOURCES:
        return recorded_tables(project_root, source) or set()
    try:
        sql = "SELECT 1 FROM _dango_file_metadata WHERE source_name = ? LIMIT 1"
        return {source.name.casefold()} if _query(duckdb_path, sql, [source.name]) else set()
    except duckdb.CatalogException:  # no file source has loaded into this warehouse yet
        return set()


def _listed(tables: Iterable[str]) -> str:
    names = sorted(tables)
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return ", ".join(names[:5]) + more


def shared_dataset_refusal(
    project_root: Path,
    source_name: str,
    dataset: str,
    tables: Iterable[str],
    given: Iterable[DataSource],
    duckdb_path: Path,
) -> str | None:
    """Why a full refresh of *source_name* must not drop or empty *tables* of *dataset* (None: it may).

    It is refused when another configured source (enabled or not) or another source of this sync
    loads into *dataset* and either writes one of *tables* or has no record of what it writes; when
    *dataset* is shared in that way and one of *tables* is already there but not in the record of
    *source_name*; and when the configuration or the warehouse cannot be read.
    """
    wanted = {name.casefold(): name for name in tables}
    if not wanted:
        return None
    start = f"Source '{source_name}' was not fully refreshed: "
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("shared_dataset_config_unreadable", error_type=type(exc).__name__)
        return (
            f"{start}.dango/sources.yml could not be read, so Dango cannot tell whether another "
            f"source loads into {dataset}. No data was dropped or loaded. Fix the file and run the "
            "refresh again."
        )
    everyone = [*given, *configured]
    overlaps: dict[str, set[str]] = {}
    unknown: set[str] = set()
    sharers: set[str] = set()
    for other in everyone:
        if other.name == source_name or dataset.casefold() not in schemas_of(other):
            continue
        sharers.add(other.name)
        known = recorded_tables(project_root, other)
        if known is None:
            unknown.add(other.name)
        elif common := wanted.keys() & known:
            overlaps.setdefault(other.name, set()).update(wanted[key] for key in common)
    end = f" No data was dropped or loaded. {_OWN_DATASET}, then run the refresh again."
    if overlaps:
        theirs = ", and with ".join(
            f"source '{name}', which also writes the table(s) {_listed(shared)}"
            for name, shared in sorted(overlaps.items())
        )
        return (
            f"{start}it shares the dataset {dataset} with {theirs}. A full refresh drops or "
            f"empties those tables before reloading them with the rows of '{source_name}' only.{end}"
        )
    if unknown:
        theirs = " and with ".join(
            f"source '{name}', and Dango has no record of the tables '{name}' writes"
            for name in sorted(unknown)
        )
        return (
            f"{start}it shares the dataset {dataset} with {theirs}, so a full refresh of "
            f"'{source_name}' could remove its rows.{end}"
        )
    if not sharers:
        return None
    # The other sources' records can lack a table they wrote, so a table that is already there
    # must be on record as this source's own
    theirs = " and with ".join(f"source '{name}'" for name in sorted(sharers))
    start = f"{start}it shares the dataset {dataset} with {theirs}, and "
    try:
        present = wanted.keys() & _present_tables(duckdb_path, dataset)
        own = next((source for source in everyone if source.name == source_name), None)
        if present and own is not None:
            present -= _own_tables(project_root, duckdb_path, own)
    except Exception as exc:
        logger.debug("shared_dataset_warehouse_unreadable", error_type=type(exc).__name__)
        return (
            f"{start}the warehouse could not be read to see which tables are already there. No "
            "data was dropped or loaded. Run the refresh again."
        )
    if present:
        return (
            f"{start}the table(s) {_listed(wanted[key] for key in present)} already there are not "
            f"in Dango's record of what '{source_name}' writes, so they may hold another source's "
            f"rows.{end}"
        )
    return None


def shared_dataset_warnings(
    project_root: Path, sources: Iterable[DataSource]
) -> list[tuple[str, str]]:
    """``(source, warning)`` for each pair of sources that share a dataset and may share a table."""
    found = []
    for first, second in combinations(sorted(sources, key=lambda source: source.name), 2):
        theirs = schemas_of(second)
        dataset = next((name for name in schemas_of(first) if name in theirs), None)
        if dataset is None or first.name == second.name:
            continue
        mine = recorded_tables(project_root, first)
        other = recorded_tables(project_root, second)
        start = f"Sources '{first.name}' and '{second.name}' share the dataset {dataset} and "
        if mine is not None and other is not None:
            if not mine & other:
                continue
            text = (
                f"both write the table(s) {_listed(mine & other)}. `dango sync --full-refresh` of "
                "either can be refused."
            )
        elif mine is None and other is None:
            text = (
                "Dango has no record of the tables either one writes, so `dango sync "
                "--full-refresh` of either can be refused."
            )
        else:
            unknown, refused = (first, second) if mine is None else (second, first)
            text = (
                f"Dango has no record of the tables '{unknown.name}' writes, so `dango sync "
                f"{refused.name} --full-refresh` can be refused."
            )
        found.append((first.name, f"{start}{text} {_OWN_DATASET}."))
    return found
