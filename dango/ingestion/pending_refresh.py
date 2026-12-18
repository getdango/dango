"""dango/ingestion/pending_refresh.py

What a `--full-refresh` must not discard of the resources it does not reload.

Rows waiting to load: a full refresh discards the packages an earlier failed run left (the staged
path drops them after its swap, the replace-only path drops the whole pipeline), so it must not run
when some belong to a resource this run does not reload (narrowed or removed): that resource's
position is already past them. Saved positions: the replace-only path drops the pipeline's state, so
the state of a resource of the source that this run does not extract is put back.
Reads and writes the local pipeline only. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import copy
from typing import Any

from dango.ingestion.waiting_packages import job_has_rows
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["put_back_resource_state", "unreloaded_resource_state", "unreloaded_rows_refusal"]


def _may_hold_rows(job: Any) -> bool:
    """False only for a job file known to hold no row (an empty replace or append job)."""
    return job_has_rows(job.file_path, job.job_file_info.file_format) is not False


def _waiting_resources(pipeline: Any) -> set[tuple[str, str]]:
    """(dlt source, resource) with rows in a package that was extracted or normalized, not loaded.

    Rows of a nested table come with rows of its root table, which records the resource. A job
    known to hold no row is left out: discarding it loses nothing (an empty replace job would only
    empty the table). A package that cannot be read is left out: a full refresh is also how a
    broken pipeline folder is repaired.
    """
    waiting: set[tuple[str, str]] = set()
    stores = (
        (
            pipeline.list_extracted_load_packages,
            lambda: pipeline._get_normalize_storage().extracted_packages,
        ),
        (
            pipeline.list_normalized_load_packages,
            lambda: pipeline._get_load_storage().normalized_packages,
        ),
    )
    for list_packages, storage in stores:
        for load_id in list_packages():
            try:
                schema = storage().load_schema(load_id)
                for jobs in pipeline.get_load_package_info(load_id).jobs.values():
                    for job in jobs:
                        table = job.job_file_info.table_name
                        name = schema.tables.get(table, {}).get("resource")
                        if name and not table.startswith("_dlt") and _may_hold_rows(job):
                            waiting.add((schema.name, name))
            except Exception as exc:
                logger.debug("pending_package_unreadable", error_type=type(exc).__name__)
    return waiting


def unreloaded_rows_refusal(pipeline: Any, source: Any, source_name: str) -> str | None:
    """Why *source_name* must not be fully refreshed now, or None.

    Rows are this source's own only when they come from its own dlt source; a resource of the same
    name in another dlt source (a shared pipeline_name) is not reloaded by this refresh. Refuses
    only on what can be read: if dlt cannot say what is waiting, the refresh runs as before.
    The text also covers a plain sync that keeps failing on those rows (N16): the full refresh
    with the resource included replaces them, and a resource the source no longer defines is put
    back for that one run; deleting the pipeline folder is named as no way past it (locally both
    syncs are then refused; with an operator's ``DLT_DATA_DIR``, as on a server, the next sync
    starts over and loads rows twice).
    """
    try:
        selected = set(source.selected_resources)
        defined = set(source.resources)
        mine = source.schema.name
        waiting = [
            (origin, name)
            for origin, name in _waiting_resources(pipeline)
            if origin != mine or name not in selected
        ]
    except Exception as exc:
        logger.debug("pending_packages_unreadable", error_type=type(exc).__name__)
        return None
    if not waiting:
        return None
    own = sorted({name for origin, name in waiting if origin == mine})
    others = sorted({origin for origin, _name in waiting if origin != mine})
    lost = sorted({name for _origin, name in waiting})
    message = (
        f"Source '{source_name}' was not fully refreshed: rows from an earlier failed sync are "
        f"still waiting to load for {', '.join(lost)}, which this full refresh "
        f"{'does not reload and ' if own else ''}would discard. Nothing was changed."
    )
    if own:
        names = ", ".join(own)
        message += (
            f" Run `dango sync {source_name}` without --full-refresh so they load, then run the "
            f"full refresh again. If that sync keeps failing on them, run the full refresh with "
            f"{names} included instead: it reloads {names} from the start and replaces the "
            "waiting rows."
        )
        removed = [name for name in own if name not in defined]
        if removed:
            gone = ", ".join(removed)
            message += (
                f" {gone} {'is' if len(removed) == 1 else 'are'} no longer part of this source: "
                "add it back for that one full refresh (you can remove it again afterwards). "
                "Do not delete the pipeline folder instead: it is not a way past this. On "
                "this computer the plain sync and the full refresh are then both refused; on "
                "a server the next sync starts over and loads rows a second time."
            )
    if others:
        # a shared pipeline_name: a sync of this source would load them into this source's schema
        message += (
            f" Rows were extracted by the dlt source {', '.join(others)}: if another source in "
            "sources.yml uses the same pipeline_name, sync that source instead, so they load into "
            "its own schema, then run the full refresh again. If there is none, "
            f"`dango sync {source_name}` loads them."
        )
    return message


def unreloaded_resource_state(pipeline: Any, source: Any) -> dict[tuple[str, str], Any]:
    """Saved state of the source's resources that this run does not extract, by (dlt source, name).

    A resource this run extracts is not in it, the parents of a selected one included (listed in
    the source or not): it starts over. Neither is state under a name the source has no resource
    for. Empty when the state cannot be read, as a full refresh also repairs a broken pipeline.
    """
    try:
        extracted = {pipe.name for pipe in source.resources.extracted_pipes}
        left_out = set(source.resources) - extracted
        return {
            (origin, name): copy.deepcopy(state)
            for origin, section in pipeline.state.get("sources", {}).items()
            for name, state in section.get("resources", {}).items()
            if name in left_out
        }
    except Exception as exc:
        logger.debug("pipeline_state_unreadable", error_type=type(exc).__name__)
        return {}


def put_back_resource_state(pipeline: Any, saved: dict[tuple[str, str], Any]) -> None:
    """Write what `unreloaded_resource_state` returned into the new, empty *pipeline*."""
    if not saved:
        return
    with pipeline.managed_state() as state:
        for (origin, name), value in saved.items():
            section = state.setdefault("sources", {}).setdefault(origin, {})
            section.setdefault("resources", {})[name] = value
