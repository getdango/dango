"""dango/ingestion/shared_dataset.py

Sources can load into one dataset (a `dlt_native` `dataset_name`). A staged `--full-refresh`, and the
full refresh of a file source, drop or empty tables of that dataset. In a dataset that another source
also loads into, Dango cannot tell whose rows a table holds, so they are refused when one of those
tables already exists; tables that are not there yet are created. Also the `dango validate` warning
for sources that share a dlt pipeline name (`pipeline_claims.py` refuses their full refresh). Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Iterable
from itertools import combinations
from pathlib import Path
from typing import Any

import duckdb

from dango.config.loader import ConfigLoader
from dango.config.models import DataSource, SourceType
from dango.config.source_datasets import pipeline_name_of, schemas_of
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "shared_dataset_note",
    "shared_dataset_refusal",
    "shared_dataset_warnings",
    "shared_pipeline_warnings",
]

_RENAME = (
    "Only a dlt_native source can set a dataset_name: give these sources names that lead to "
    "different datasets, and check their rows there before any further full refresh."
)


def _query(duckdb_path: Path, sql: str, params: list[str]) -> list[tuple]:
    conn = duckdb.connect(str(duckdb_path), config={"access_mode": "read_only"})
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _present_tables(duckdb_path: Path, dataset: str, conn: Any | None) -> set[str]:
    """The tables of *dataset* in the warehouse, case-folded; read through *conn* when given."""
    sql = "SELECT table_name FROM information_schema.tables WHERE lower(table_schema) = lower(?)"
    if conn is not None:
        rows = conn.execute(sql, [dataset]).fetchall()
    elif duckdb_path.exists():
        rows = _query(duckdb_path, sql, [dataset])
    else:
        rows = []
    return {str(name).casefold() for (name,) in rows}


def _listed(tables: Iterable[str]) -> str:
    names = sorted(tables)
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return ", ".join(names[:5]) + more


def _can_move(source: DataSource | None) -> bool:
    return source is not None and source.type == SourceType.DLT_NATIVE


def _advice(source_name: str, own: DataSource | None, others: dict[str, DataSource]) -> str:
    """How to separate the datasets without losing rows, naming the refreshed source first."""
    names = sorted(others)
    if _can_move(own):
        theirs = " or ".join(f"'{name}'" for name in names)
        return (
            f"Give '{source_name}' a dataset_name of its own, then run `dango sync {source_name} "
            "--full-refresh` so its history is loaded there. Check its rows there before any full "
            f"refresh of {theirs}."
        )
    if not all(_can_move(other) for other in others.values()):
        return _RENAME
    theirs = " and ".join(f"'{name}'" for name in names)
    each = "a dataset_name of its own" if len(names) == 1 else "each a dataset_name of its own"
    commands = " and ".join(f"`dango sync {name} --full-refresh`" for name in names)
    whose = "its" if len(names) == 1 else "their"
    return (
        f"'{source_name}' cannot change its dataset. Give {theirs} {each}, run {commands} so {whose} "
        f"history is loaded there, check {whose} rows are all there, then run this refresh again."
    )


def shared_dataset_refusal(
    project_root: Path,
    source_name: str,
    dataset: str,
    tables: Iterable[str],
    given: Iterable[DataSource],
    duckdb_path: Path,
    conn: Any | None = None,
) -> str | None:
    """Why a full refresh of *source_name* must not drop or empty *tables* of *dataset* (None: it may).

    It is refused when another configured source (enabled or not) or another source of this sync
    loads into *dataset* and one of *tables* already exists there, and when the configuration or the
    warehouse cannot be read. A dataset no other source loads into is not looked at. Pass *conn* to
    read through an open connection, so that the answer holds until its transaction ends.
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
    others = {
        other.name: other
        for other in everyone
        if other.name != source_name and dataset.casefold() in schemas_of(other)
    }
    if not others:
        return None
    theirs = " and with ".join(f"source '{name}'" for name in sorted(others))
    start = f"{start}it shares the dataset {dataset} with {theirs}, and "
    try:
        present = wanted.keys() & _present_tables(duckdb_path, dataset, conn)
    except Exception as exc:
        logger.debug("shared_dataset_warehouse_unreadable", error_type=type(exc).__name__)
        return (
            f"{start}the warehouse could not be read to see which tables are already there. No "
            "data was dropped or loaded. Run the refresh again."
        )
    if not present:
        return None
    own = next((source for source in everyone if source.name == source_name), None)
    return (
        f"{start}the table(s) {_listed(wanted[key] for key in present)} already exist there. A "
        f"full refresh drops or empties them and reloads the rows of '{source_name}' only. No data "
        f"was dropped or loaded. {_advice(source_name, own, others)}"
    )


def shared_dataset_note(project_root: Path, source_name: str, dataset: str) -> str | None:
    """For a plain sync's refusal: that a full refresh of *source_name* is refused in a shared dataset.

    None when no other configured source loads into *dataset*, or sources.yml cannot be read (the
    full refresh then says so itself).
    """
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("shared_dataset_config_unreadable", error_type=type(exc).__name__)
        return None
    others = {
        other.name: other
        for other in configured
        if other.name != source_name and dataset.casefold() in schemas_of(other)
    }
    if not others:
        return None
    theirs = " and with ".join(f"source '{name}'" for name in sorted(others))
    own = next((source for source in configured if source.name == source_name), None)
    return (
        f"'{source_name}' shares the dataset {dataset} with {theirs}, so its full refresh is "
        f"refused until they are separated: {_advice(source_name, own, others)}"
    )


def shared_dataset_warnings(sources: Iterable[DataSource]) -> list[tuple[str, str]]:
    """``(source, warning)`` for each pair of sources that load into one dataset."""
    found = []
    for first, second in combinations(sorted(sources, key=lambda source: source.name), 2):
        theirs = schemas_of(second)
        dataset = next((name for name in schemas_of(first) if name in theirs), None)
        if dataset is None or first.name == second.name:
            continue
        # Name a source that can change its dataset, the first one when both can
        moved, other = (second, first) if not _can_move(first) else (first, second)
        if _can_move(moved):
            advice = (
                f"Give '{moved.name}' a dataset_name of its own, run `dango sync {moved.name} "
                "--full-refresh` so its history is loaded there, and check its rows there before "
                f"any full refresh of '{other.name}'."
            )
        else:
            advice = _RENAME
        found.append(
            (
                first.name,
                f"Sources '{first.name}' and '{second.name}' share the dataset {dataset}. A plain "
                "sync of one can change the other's rows, and `dango sync --full-refresh` of "
                f"either is refused once the tables it would replace exist there. {advice}",
            )
        )
    return found


def shared_pipeline_warnings(sources: Iterable[DataSource]) -> list[tuple[str, str]]:
    """``(source, warning)`` for each pair of sources that use one dlt pipeline name.

    Case is ignored: on macOS and Windows ``KEPT`` and ``kept`` are one pipeline folder.
    """
    named = [(source.name, pipeline_name_of(source)) for source in sources]
    found = []
    for (first, pipeline), (second, other) in combinations(sorted(named, key=lambda n: n[0]), 2):
        if pipeline is None or other is None or pipeline.casefold() != other.casefold():
            continue
        found.append(
            (
                first,
                f"Sources '{first}' and '{second}' use the same dlt pipeline name '{pipeline}', so "
                "they share saved positions and rows waiting to load. Give each its own "
                "pipeline_name. A source whose pipeline name changes starts without its saved "
                "position, so a plain sync would load its rows a second time: sync both "
                "successfully first, then run `dango sync <source> --full-refresh` for the renamed "
                "one before any other sync of it, if it can return its full history.",
            )
        )
    return found
