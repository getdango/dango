"""dango/ingestion/run_packages.py

The load packages a sync loads, package by package. dlt's `load()` loads every package that waits
(normalized, not loaded), oldest load id first, an earlier failed run's included. What that load
does to each table is read by `waiting_packages.read_load_plan()`.

- `run_load_ids()` / `older_than_run()`: which waiting packages are older than this run, when
  listing them at the start of the run failed: every waiting package except the ones this run's
  extract made (dlt's `ExtractInfo.loads_ids`); only when dlt does not say, by load id against the
  time the run started (`made_before()`: dlt's load id is the time the package was made). So only
  this run's packages are ever dropped.

Reads the local pipeline only. Local code: Windows, macOS and Linux.
"""

from __future__ import annotations

from typing import Any

from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["made_before", "older_than_run", "run_load_ids"]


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
