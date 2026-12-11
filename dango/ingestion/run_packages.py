"""dango/ingestion/run_packages.py

Which waiting load packages are this run's. dlt's `load()` loads every package that waits
(normalized, not loaded), oldest load id first, an earlier failed run's included. What that load
does to each table is read by `waiting_packages.read_load_plan()`.

- `run_load_ids()`: the load ids of the packages one extract step made (dlt's
  `ExtractInfo.loads_ids`). They are the only record of which waiting packages are this run's: a
  refused run deletes exactly those, and an older package an earlier failed run left stays.

Reads the local pipeline only. Local code: Windows, macOS and Linux.
"""

from __future__ import annotations

from typing import Any

__all__ = ["run_load_ids"]


def run_load_ids(extract_info: Any) -> frozenset[str] | None:
    """The load ids of the packages one extract step made (None when dlt does not say)."""
    ids = getattr(extract_info, "loads_ids", None)
    if not isinstance(ids, list | tuple | set | frozenset) or not all(
        isinstance(load_id, str) for load_id in ids
    ):
        return None
    return frozenset(ids)
