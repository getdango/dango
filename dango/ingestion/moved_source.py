"""dango/ingestion/moved_source.py

A13: a source whose `dataset_name` changed keeps its saved position, so its next plain sync loads only
new rows into the new dataset, and the rows it loaded so far stay in the old one. When that old
dataset is shared, a replace or full refresh of the other source would then remove them: the only
copy of that history. `moved_source_refusal()` refuses that plain sync until the source's
`--full-refresh` has loaded its history into the new dataset. The same holds when the old dataset
is not shared (OOS-1 of PR-919): the new dataset would silently lack the history. A source with
no table that continues from a saved position (replace tables, or append/merge without a cursor) is
never refused: its plain sync reloads every row. Only the tables of the run's own dlt source schema
count (`schema_name`): another source on the same pipeline name has its own. Local code: runs on Windows, macOS and
Linux.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

import duckdb

from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.source_datasets import dlt_dataset_name, pipeline_name_of, schemas_of
from dango.ingestion.dataset_writers import (
    Writer,
    loaded_writers,
    local_writers,
    saved_incremental_tables,
)
from dango.ingestion.interrupts import reraise_if_interrupt
from dango.logging import get_logger
from dango.validation import quote_identifier

logger = get_logger(__name__)

__all__ = ["moved_source_refusal"]


def moved_source_refusal(
    project_root: Path,
    source_name: str,
    pipeline_name: str,
    saved: tuple[str | None, frozenset[str]],
    dataset: str,
    given: Iterable[DataSource],
    warehouse: Callable[[], Path],
    schema_name: str | None = None,
) -> str | None:
    """Why a plain sync of a source whose dataset changed must wait for its full refresh (None: it may).

    *saved* is what `dataset_writers.saved_dataset()` read before this run (the dataset the saved
    state names, and its tables). When that is not *dataset*, the old dataset is shared (another
    configured source loads into it, or another pipeline of this project loaded rows there), the
    dataset's `_dlt_pipeline_state` records this pipeline, and a table it wrote is still there,
    those rows are the only copy of its history: a plain sync continues from the saved position into
    the new dataset, and a replace or full refresh of the other source would then remove them.
    `dango sync <source> --full-refresh` loads the history into the new dataset first. Sources
    that share one pipeline name (a `dango validate` warning) share its saved state too, so the
    dataset another of them loads into is not an old one.
    """
    old, tables = saved
    if old is None or not tables:
        return None
    old = dlt_dataset_name(old)
    if old.casefold() in (dataset.casefold(), dlt_dataset_name(dataset).casefold()):
        return None
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception:
        configured = []
    everyone = [*given, *configured]
    if any(
        other.name != source_name
        and (pipeline_name_of(other) or "").casefold() == pipeline_name.casefold()
        and old.casefold() in schemas_of(other)
        for other in everyone
    ):
        return None  # another source of this pipeline loads there: the saved state is its too
    sharers = sorted(
        {
            other.name
            for other in everyone
            if other.name != source_name and old.casefold() in schemas_of(other)
        }
    )
    own = (source_name, pipeline_name)
    shared = bool(sharers) or bool(
        local_writers(
            project_root,
            old,
            own,
            [name for other in everyone if (name := pipeline_name_of(other))],
        )
    )
    # A replace-only source reloads every row into the new dataset: nothing is left behind. In a
    # shared dataset the old rows are the only copy, so any non-replace table counts; otherwise
    # a table counts when the source saved a position
    incremental = tables & saved_incremental_tables(
        project_root, pipeline_name, schema_name, shared
    )
    if not incremental:
        return None
    if not warehouse().exists():
        return None
    start = f"Source '{source_name}' was not synced: "
    try:
        conn = duckdb.connect(str(warehouse()), config={"access_mode": "read_only"})
        try:
            mine = Writer(pipeline_name, Path(), tables)
            loaded, present = loaded_writers(
                [mine], old, lambda sql, params: conn.execute(sql, params).fetchall()
            )
            if schema_name is not None and "_dlt_version" in present:
                # tables of the same names may be another source's: dlt records each schema it
                # loaded into a dataset
                table = f"{quote_identifier(old)}._dlt_version"
                # identifier quoted by quote_identifier; the value is a parameter
                sql = f"SELECT 1 FROM {table} WHERE schema_name = ? LIMIT 1"  # nosec B608
                theirs = not conn.execute(sql, [schema_name]).fetchall()
                if theirs:
                    return None
            if not shared:
                loaded = [mine]  # no sharer: the tables alone are the evidence
        finally:
            conn.close()
    except Exception as exc:
        reraise_if_interrupt(exc)
        logger.debug("moved_source_warehouse_unreadable", error_type=type(exc).__name__)
        return (
            f"{start}its dataset changed from {old} to {dataset}, and the warehouse could not be "
            f"read to see whether its rows are still in {old}. Nothing was loaded. Run "
            f"`dango sync {source_name} --full-refresh`, or sync again once the warehouse can be "
            "read."
        )
    kept = sorted(incremental & present)
    if not loaded or not kept:
        return None
    if not shared:
        return (
            f"{start}its dataset_name changed from {old} to {dataset}, and {old} still holds its "
            f"table(s) {', '.join(kept)}. A plain sync continues from the saved position and would "
            f"load only new rows into {dataset}, which would then lack the rows loaded so far. "
            f"Nothing was loaded. Run `dango sync {source_name} --full-refresh` first: it loads "
            f"all of its rows into {dataset} (or set dataset_name back to {old})."
        )
    who = " and ".join(f"source '{name}'" for name in sharers) or "another pipeline"
    return (
        f"{start}its dataset_name changed from {old} to {dataset}, and {old}, which {who} also "
        f"loads into, still holds its table(s) {', '.join(kept)}: the only copy of the rows it "
        f"loaded so far. A plain sync would load only new rows into {dataset}, and a later "
        "replace or full refresh of the other source could then remove the old ones. Nothing was "
        f"loaded. Run `dango sync {source_name} --full-refresh` first: it loads all of its rows "
        f"into {dataset} (or set dataset_name back to {old})."
    )
