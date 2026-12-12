"""dango/ingestion/run_packages.py

The load packages a sync loads, package by package. dlt's `load()` loads every package that waits
(normalized, not loaded), oldest load id first, an earlier failed run's included. For a replace
table the last package that writes its table chain (the root table and its nested tables) decides
what the table holds: dlt copies the whole chain from staging at the end of each package.

- `rows_after_load()`: the rows each table gets from that last package, for the empty-replace
  guard. A run's combined count (`norm_info.row_counts`) adds an older package's rows to this
  run's and can hide that this run's package empties a table.
- `run_load_ids()`: the load ids of the packages one extract step made (dlt's
  `ExtractInfo.loads_ids`). They are the record of which waiting packages are this run's: a
  refused run deletes exactly those, and an older package an earlier failed run left stays.
- `RunLoadIds`: collects them over every extract step of one run, the retries' included. A step
  that raised has them too: dlt's `PipelineStepFailed` carries the step's `ExtractInfo`, and dlt
  records each step's `ExtractInfo` in the pipeline's trace, also when the call then raises (an
  error or Ctrl+C right after dlt committed the package). Without either, the ids are unknown
  (not "none"): the runner then falls back to a listing taken before the extract.

Reads the local pipeline only. Local code: Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["RunLoadIds", "rows_after_load", "run_load_ids"]


def _rows_by_package(norm_info: Any) -> dict[str, dict[str, int]]:
    """Rows per table of each package this normalize step made (empty when dlt cannot say)."""
    counts: dict[str, dict[str, int]] = {}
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


def _root(parents: Mapping[str, str], table: str) -> str:
    seen = {table}
    while table in parents and parents[table] not in seen:
        table = parents[table]
        seen.add(table)
    return table


def rows_after_load(pipeline: Any, norm_info: Any) -> dict[str, int]:
    """Rows each table of this run's normalize step holds once dlt has loaded every package.

    A table whose chain is last written by a package this step normalized gets that package's
    rows (0 when the package writes the chain but not the table). Otherwise, and when the waiting
    packages cannot be read, the run's combined count is used, as before.
    """
    combined = {k: v for k, v in norm_info.row_counts.items() if not k.startswith("_dlt")}
    known = _rows_by_package(norm_info)
    if not known:
        return combined
    parents: dict[str, str] = {}
    last: dict[str, str] = {}
    try:
        for load_id in sorted(pipeline.list_normalized_load_packages()):
            info = pipeline.get_load_package_info(load_id)
            for name, table in info.schema.tables.items():
                if table.get("parent"):
                    parents[name] = table["parent"]
            for jobs in info.jobs.values():
                for job in jobs:
                    name = job.job_file_info.table_name
                    if not name.startswith("_dlt"):
                        last[_root(parents, name)] = load_id
    except Exception as exc:
        logger.debug("pending_packages_unreadable", error_type=type(exc).__name__)
        return combined
    rows = dict(combined)
    for table in set(combined) | {t for counts in known.values() for t in counts}:
        load_id = last.get(_root(parents, table))
        if load_id in known and not table.startswith("_dlt"):
            rows[table] = known[load_id].get(table, 0)
    return rows


def run_load_ids(extract_info: Any) -> frozenset[str] | None:
    """The load ids of the packages one extract step made (None when dlt does not say)."""
    ids = getattr(extract_info, "loads_ids", None)
    if not isinstance(ids, list | tuple | set | frozenset) or not all(
        isinstance(load_id, str) for load_id in ids
    ):
        return None
    return frozenset(ids)


def _last_step(pipeline: Any) -> Any:
    """The newest step in the pipeline's in-memory trace (None when there is none)."""
    steps = getattr(getattr(pipeline, "_last_trace", None), "steps", None)
    return steps[-1] if steps else None


def _ids_of_failed_step(pipeline: Any, before: Any, exc: BaseException) -> frozenset[str] | None:
    """The load ids an extract call that raised *exc* made (None when dlt does not say)."""
    step_info = getattr(exc, "step_info", None)  # dlt's PipelineStepFailed
    if step_info is not None:
        return run_load_ids(step_info)
    step = _last_step(pipeline)
    if step is not before:  # dlt recorded this call's step
        if getattr(step, "step", None) != "extract":
            return None
        return run_load_ids(getattr(step, "step_info", None))
    traced = getattr(getattr(pipeline, "config", None), "enable_runtime_trace", None)
    # no new step although dlt traces every step: dlt's extract never ran, so it made nothing
    return frozenset() if traced is True else None


class RunLoadIds:
    """The load ids of the packages one run's extract steps made, the retries' included."""

    def __init__(self) -> None:
        self._ids: set[str] | None = set()

    @property
    def ids(self) -> frozenset[str] | None:
        """This run's load ids so far (None once a step's ids could not be told)."""
        return None if self._ids is None else frozenset(self._ids)

    def extract(self, pipeline: Any, source: Any) -> Any:
        """``pipeline.extract(source)``, noting the load ids it made, also when it raises."""
        before = _last_step(pipeline)
        try:
            info = pipeline.extract(source)
        except BaseException as exc:
            self._note(_ids_of_failed_step(pipeline, before, exc))
            raise
        self._note(run_load_ids(info))
        return info

    def _note(self, ids: frozenset[str] | None) -> None:
        if ids is None:
            self._ids = None
        elif self._ids is not None:
            self._ids |= ids
