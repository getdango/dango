"""dango/ingestion/shared_dataset.py

Sources can load into one dataset (a `dlt_native` `dataset_name`). A staged `--full-refresh`, and the
full refresh of a file source, drop or empty tables of that dataset. In a dataset that another source
also loads into, Dango cannot tell whose rows a table holds, so they are refused when one of those
tables already exists; tables that are not there yet are created. A full refresh is refused too
when another local dlt pipeline of this project (a removed source's, say) loaded rows into a table it
would drop or empty (`dataset_writers.py`). A plain load (`plain_load_check()`) is refused when it
would replace a table into which another such pipeline loaded rows; it only prints a note when it
appends or merges into one. Also the `dango validate` warning for sources that share a dlt pipeline
name (`pipeline_claims.py` refuses their full refresh). Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from itertools import combinations
from pathlib import Path
from typing import Any

import duckdb

from dango.config.loader import ConfigLoader
from dango.config.models import DataSource, SourceType
from dango.config.source_datasets import pipeline_name_of, schemas_of
from dango.ingestion.dataset_writers import (
    Writer,
    load_tables,
    loaded_writers,
    local_writers,
)
from dango.ingestion.interrupts import reraise_if_interrupt
from dango.ingestion.staging_cleanup import MergeStagingRefused
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "SharedTableRefused",
    "plain_load_check",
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


class SharedTableRefused(MergeStagingRefused):
    """A plain load would remove rows another pipeline loaded into a table of its dataset.

    A `MergeStagingRefused`, so both sync methods handle it alike: nothing is written, this run's
    packages are dropped and the pipeline state is put back.
    """


def _advice(
    source_name: str,
    own: DataSource | None,
    others: dict[str, DataSource],
    again: str = "run this refresh again",
) -> str:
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
        f"history is loaded there, check {whose} rows are all there, then {again}."
    )


def shared_dataset_refusal(
    project_root: Path,
    source_name: str,
    dataset: str,
    tables: Iterable[str],
    given: Iterable[DataSource],
    duckdb_path: Path,
    conn: Any | None = None,
    *,
    pipeline_name: str | None = None,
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
        own_names = (pipeline_name, *_own_names(source_name, everyone))
        return _unclaimed_refusal(
            project_root, source_name, dataset, wanted, everyone, duckdb_path, conn, own_names
        )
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


def _own_names(source_name: str, sources: Iterable[DataSource]) -> tuple[str, ...]:
    """The source's own name and pipeline name: its own local folder, or its earlier one."""
    own = next((source for source in sources if source.name == source_name), None)
    return (source_name, (pipeline_name_of(own) if own is not None else None) or source_name)


def _by_pipeline(sources: Iterable[DataSource]) -> dict[str, DataSource]:
    """The configured (or given) source using each pipeline name, case-folded."""
    found: dict[str, DataSource] = {}
    for source in sources:
        name = pipeline_name_of(source)
        if name:
            found.setdefault(name.casefold(), source)
    return found


def _who(writers: Iterable[Writer], sources: dict[str, DataSource]) -> str:
    parts = []
    for writer in writers:
        source = sources.get(writer.pipeline.casefold())
        if source is None:
            parts.append(
                f"the pipeline '{writer.pipeline}', which no configured source uses (for example "
                "a removed source)"
            )
        elif source.name.casefold() == writer.pipeline.casefold():
            parts.append(f"source '{source.name}'")
        else:
            parts.append(f"source '{source.name}' (pipeline '{writer.pipeline}')")
    return " and ".join(parts)


def _unclaimed_advice(source_name: str, own: DataSource | None, writers: list[Writer]) -> str:
    """How to go on when no configured source loads the rows: keep them, or let them go."""
    folders = " and ".join(str(writer.folder) for writer in writers)
    keep = (
        f"To keep them where they are, give '{source_name}' a dataset_name of its own, then run "
        f"`dango sync {source_name} --full-refresh` so its history is loaded there. Otherwise "
        "copy"
        if _can_move(own)
        else "Copy"
    )
    return (
        f"{keep} the rows you want to keep into another schema, then delete the folder {folders} "
        "(only that pipeline's saved state: its rows stay in the warehouse) and run this again. "
        f"If that pipeline was an earlier name of '{source_name}', its rows are its own: delete "
        "the folder and run this again."
    )


def _writer_advice(
    source_name: str,
    own: DataSource | None,
    writers: list[Writer],
    sources: dict[str, DataSource],
    dataset: str,
    again: str,
) -> str:
    """The advice for each kind of writer: a configured sharer, a source that moved, or neither."""
    here: dict[str, DataSource] = {}
    moved: list[str] = []
    unclaimed: list[Writer] = []
    for writer in writers:
        source = sources.get(writer.pipeline.casefold())
        if source is None:
            unclaimed.append(writer)
        elif dataset.casefold() in schemas_of(source):
            here[source.name] = source
        else:
            moved.append(source.name)
    advice = [_advice(source_name, own, here, again)] if here else []
    for name in sorted(set(moved)):
        advice.append(
            f"Source '{name}' now loads into another dataset: run `dango sync {name} "
            f"--full-refresh` so its history is loaded there, check its rows are all there, then "
            f"{again}."
        )
    if unclaimed:
        advice.append(_unclaimed_advice(source_name, own, unclaimed))
    return " ".join(advice)


def _writer_reader(duckdb_path: Path, conn: Any | None) -> Callable[[str, list[Any]], list[tuple]]:
    if conn is not None:
        return lambda sql, params: conn.execute(sql, params).fetchall()
    return lambda sql, params: _query(duckdb_path, sql, params)


def _unclaimed_refusal(
    project_root: Path,
    source_name: str,
    dataset: str,
    wanted: dict[str, str],
    everyone: list[DataSource],
    duckdb_path: Path,
    conn: Any | None,
    own_names: Iterable[str | None],
) -> str | None:
    """Why a full refresh must not drop or empty a table another local pipeline loaded rows into.

    For a dataset no other configured source loads into: a removed source's pipeline, or a source
    that moved to another dataset since its last sync. Only this project's local pipelines are
    known; without one, the warehouse is not read.
    """
    candidates = local_writers(
        project_root, dataset, [name for name in own_names if name], _by_pipeline(everyone)
    )
    if not candidates or (conn is None and not duckdb_path.exists()):
        return None
    start = f"Source '{source_name}' was not fully refreshed: "
    try:
        writers, present = loaded_writers(candidates, dataset, _writer_reader(duckdb_path, conn))
    except Exception as exc:
        reraise_if_interrupt(exc)
        logger.debug("shared_dataset_warehouse_unreadable", error_type=type(exc).__name__)
        return (
            f"{start}another pipeline of this project loads into {dataset}, and the warehouse "
            "could not be read to see which of its tables are already there. No data was dropped "
            "or loaded. Run the refresh again."
        )
    hits = sorted(key for key in wanted if key in present and any(key in w.tables for w in writers))
    if not hits:
        return None
    theirs = [writer for writer in writers if any(key in writer.tables for key in hits)]
    own = next((source for source in everyone if source.name == source_name), None)
    sources = _by_pipeline(everyone)
    advice = _writer_advice(source_name, own, theirs, sources, dataset, "run this refresh again")
    return (
        f"{start}{_who(theirs, sources)} loaded rows into the table(s) "
        f"{_listed(wanted[key] for key in hits)} of the dataset {dataset}. A full refresh drops "
        f"or empties them and reloads the rows of '{source_name}' only. No data was dropped or "
        f"loaded. {advice}"
    )


def plain_load_check(
    project_root: Path,
    source_name: str,
    pipeline: Any,
    dataset: str,
    given: Iterable[DataSource],
    warehouse: Callable[[], Path],
    connect: Callable[[], Any],
) -> str | None:
    """Before dlt loads *pipeline*'s waiting packages into *dataset*: whose rows that would remove.

    Raises `SharedTableRefused` when the load would replace (or retire, scd2) a table that exists
    and into which another local pipeline of this project loaded rows (`dataset_writers.py`), or
    when that cannot be checked. Returns a note when it appends or merges into such a table (rows
    mix, a shared primary key overwrites; not refused, sources may merge into one table), else
    None. Without another such pipeline, nothing else is read. Call it under the dbt lock.
    """
    listed = list(given)
    readable = True
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("shared_dataset_config_unreadable", error_type=type(exc).__name__)
        configured, readable = [], False
    everyone = [*listed, *configured]
    own_names = [getattr(pipeline, "pipeline_name", None), *_own_names(source_name, everyone)]
    candidates = local_writers(
        project_root, dataset, [name for name in own_names if name], _by_pipeline(everyone)
    )
    if not candidates or not warehouse().exists():
        return None
    try:
        changes = load_tables(pipeline)
        if not changes.removes and not changes.adds:
            return None
        conn = connect()
        try:
            writers, present = loaded_writers(
                candidates, dataset, lambda sql, params: conn.execute(sql, params).fetchall()
            )
        finally:
            conn.close()
    except Exception as exc:
        reraise_if_interrupt(exc)
        logger.debug("shared_table_check_failed", error_type=type(exc).__name__)
        raise SharedTableRefused(
            f"Source '{source_name}' was not synced: another pipeline of this project loads into "
            f"{dataset}, and Dango could not check whether this load would remove its rows. "
            "Nothing was written to the warehouse. Make sure the warehouse can be read and no "
            "other program is holding it, then sync again."
        ) from None
    sources = _by_pipeline(everyone)
    removed = sorted(changes.removes & present)
    theirs = [w for w in writers if any(key in w.tables for key in removed)]
    if theirs and not readable:
        raise SharedTableRefused(
            f"Source '{source_name}' was not synced: this load replaces the table(s) "
            f"{_listed(removed)} in the dataset {dataset}, and another pipeline loaded rows into "
            "them too. .dango/sources.yml could not be read, so Dango cannot tell which source "
            "that is. Nothing was written to the warehouse. Fix the file and sync again."
        )
    if theirs:
        hits = [key for key in removed if any(key in w.tables for w in theirs)]
        own = next((source for source in everyone if source.name == source_name), None)
        advice = _writer_advice(
            source_name, own, theirs, sources, dataset, f"sync '{source_name}' again"
        )
        raise SharedTableRefused(
            f"Source '{source_name}' was not synced: this load replaces the table(s) "
            f"{_listed(hits)} in the dataset {dataset}, and {_who(theirs, sources)} loaded rows "
            f"into them too. The load would remove those rows. Nothing was written to the "
            f"warehouse. {advice}"
        )
    added = sorted(changes.adds & present)
    mixed = [w for w in writers if any(key in w.tables for key in added)]
    if not mixed:
        return None
    hits = [key for key in added if any(key in w.tables for w in mixed)]
    return (
        f"Source '{source_name}' loads into the table(s) {_listed(hits)} of the dataset {dataset}, "
        f"and {_who(mixed, sources)} loaded rows into them too: their rows are mixed, and rows "
        "with the same primary key overwrite each other. Give each source a dataset_name of its "
        "own (see `dango validate`)."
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
