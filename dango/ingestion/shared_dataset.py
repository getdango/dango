"""dango/ingestion/shared_dataset.py

Sources can load into one dataset (a `dlt_native` `dataset_name`). A staged `--full-refresh`, and the
full refresh of a file source, drop or empty tables of that dataset, so they are refused when another
source may write one of those tables, or Dango cannot tell which tables it writes. Local code: runs
on Windows, macOS and Linux.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from itertools import combinations
from pathlib import Path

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
) -> str | None:
    """Why a full refresh of *source_name* must not drop or empty *tables* of *dataset* (None: it may).

    It is refused when another configured source (enabled or not) or another source of this sync
    loads into *dataset* and either writes one of *tables* or has no record of what it writes, and
    when the configuration cannot be read.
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
    overlaps: dict[str, set[str]] = {}
    unknown: set[str] = set()
    for other in [*configured, *given]:
        if other.name == source_name or dataset.casefold() not in schemas_of(other):
            continue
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
                f"both write the table(s) {_listed(mine & other)}, so `dango sync --full-refresh` "
                "of either can be refused, and a plain sync of one can change the other's rows."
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
