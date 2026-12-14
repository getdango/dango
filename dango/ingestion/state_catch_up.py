"""dango/ingestion/state_catch_up.py

Bring a pipeline's saved position (dlt's ``state.json``) up to the data that waits to load.

dlt stores the pipeline state an extract made inside that extract's load package and commits the
package first; ``state.json`` is saved after. A package therefore can wait with a newer state than
``state.json`` holds: an error or a kill between the two steps (a Windows lock on ``state.json``),
or a 1.0.14 sync whose load failed (1.0.14 put the old state back and kept the package). dlt's next
``load()`` loads that package whatever happens, so an extract from the older position would load
the same rows a second time (append tables, and merge tables without a key).

- `catch_up_state()`: when a waiting package (extracted or normalized, not loaded) holds a newer
  state (a higher ``_state_version``) than ``state.json``, write that state into ``state.json``
  (dlt's own encoding and atomic save; the local ``_local`` part is kept). Returns the load id
  whose state was taken, or None when nothing changed. A package or a ``state.json`` that cannot be
  read changes nothing (as before). A failed write raises `StateNotCaughtUp`: the caller must not
  extract then, or the rows would load twice.

Every state Dango keeps beside a waiting package matches it, so this changes nothing outside the
two cases above (``_keep_state_for_new_package`` keeps the state of a waiting package; an undo
deletes the packages whose state it puts back, and an unfinished undo is finished first).

Reads and writes the local pipeline only. Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

import copy
from typing import Any

from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["StateNotCaughtUp", "catch_up_state"]


class StateNotCaughtUp(OSError):
    """``state.json`` is behind a waiting package and could not be written."""


def _waiting_package_states(pipeline: Any) -> list[tuple[str, dict[str, Any]]]:
    """``(load id, pipeline state doc)`` of every waiting package that holds a state."""
    found = []
    storages = (
        pipeline._get_load_storage().normalized_packages,
        pipeline._get_normalize_storage().extracted_packages,
    )
    for storage in storages:
        try:
            load_ids = storage.list_packages()
        except FileNotFoundError:  # dlt makes the folder with the first package of that kind
            continue
        for load_id in load_ids:
            try:
                doc = storage.get_load_package_state(load_id).get("pipeline_state")
            except Exception as exc:  # one unreadable package: the others still count
                logger.debug("package_state_unreadable: %s", type(exc).__name__)
                continue
            if isinstance(doc, dict) and isinstance(doc.get("version"), int):
                found.append((load_id, doc))
    return found


def _newer_state(pipeline: Any) -> tuple[str, dict[str, Any]] | None:
    """The newest waiting package's state when it is newer than ``state.json``, else None."""
    from dlt.common.versioned_state import decompress_state
    from dlt.pipeline.state_sync import (
        PIPELINE_STATE_ENGINE_VERSION,
        mark_state_extracted,
        migrate_pipeline_state,
    )

    docs = [
        (load_id, doc)
        for load_id, doc in _waiting_package_states(pipeline)
        if doc.get("pipeline_name") == pipeline.pipeline_name
    ]
    if not docs:
        return None
    local = pipeline._get_state()  # dlt's default state (version 0) when there is no state.json
    load_id, doc = max(docs, key=lambda item: item[1]["version"])
    if doc["version"] <= local.get("_state_version", 0):
        return None
    stored = decompress_state(doc["state"])
    state: Any = migrate_pipeline_state(
        pipeline.pipeline_name,
        stored,
        stored["_state_engine_version"],
        PIPELINE_STATE_ENGINE_VERSION,
    )
    if state.get("_state_version") != doc["version"]:
        return None  # not the state the package says it holds: leave it
    state["_local"] = copy.deepcopy(local["_local"])
    mark_state_extracted(state, state["_version_hash"])  # as dlt marks it after that extract
    return load_id, state


def catch_up_state(pipeline: Any) -> str | None:
    """Write a waiting package's newer state into ``state.json``; the load id taken, or None.

    Raises `StateNotCaughtUp` when the state is behind and the write fails.
    """
    try:
        newer = _newer_state(pipeline)
    except Exception as exc:  # unreadable: change nothing, as before
        logger.debug("state_catch_up_unreadable: %s", type(exc).__name__)
        return None
    if newer is None:
        return None
    load_id, state = newer
    try:
        pipeline._save_state(state)  # dlt's writer: a temp file, then one rename
    except Exception as exc:
        raise StateNotCaughtUp(
            f"the saved position is behind data an earlier run left waiting to load, and "
            f"state.json could not be updated ({type(exc).__name__}: {exc})"
        ) from exc
    return load_id
