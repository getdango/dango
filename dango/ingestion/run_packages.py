"""dango/ingestion/run_packages.py

The load packages a sync loads, package by package. dlt's `load()` loads every package that waits
(normalized, not loaded), oldest load id first, an earlier failed run's included. For a replace
table the last package that writes its table chain (the root table and its nested tables) decides
what the table holds: dlt copies the whole chain from staging at the end of each package.

- `rows_after_load()`: the rows each table gets from that last package, for the empty-replace
  guard. A run's combined count (`norm_info.row_counts`) adds an older package's rows to this
  run's and can hide that this run's package empties a table.
- `run_load_ids()` / `older_than_run()`: which waiting packages are older than this run, when
  listing them at the start of the run failed: every waiting package except the ones this run's
  extract made (dlt's `ExtractInfo.loads_ids`); only when dlt does not say, by load id against the
  time the run started (`made_before()`: dlt's load id is the time the package was made). So only
  this run's packages are ever dropped.

Reads the local pipeline only. Local code: Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["made_before", "older_than_run", "rows_after_load", "run_load_ids"]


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


def _made_at(load_id: str) -> float | None:
    try:
        return float(load_id)
    except ValueError:
        return None


def made_before(waiting: frozenset[str] | None, started: float) -> frozenset[str] | None:
    """Of the *waiting* package ids, those made before *started* (None when *waiting* is None).

    A load id that is not a time counts as older, so it is never taken for this run's.
    """
    if waiting is None:
        return None
    return frozenset(
        load_id for load_id in waiting if (made := _made_at(load_id)) is None or made < started
    )


def run_load_ids(extract_info: Any) -> frozenset[str] | None:
    """The load ids of the packages one extract step made (None when dlt does not say)."""
    ids = getattr(extract_info, "loads_ids", None)
    if not isinstance(ids, list | tuple | set | frozenset) or not all(
        isinstance(load_id, str) for load_id in ids
    ):
        return None
    return frozenset(ids)


def older_than_run(
    waiting: frozenset[str] | None, this_run: frozenset[str] | None, started: float
) -> frozenset[str] | None:
    """The *waiting* packages that are not this run's (None when *waiting* is None).

    By this run's own load ids when known; otherwise by load id against the time the run started.
    """
    if waiting is None:
        return None
    if this_run is not None:
        return waiting - this_run
    return made_before(waiting, started)
