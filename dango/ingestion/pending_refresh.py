"""dango/ingestion/pending_refresh.py

Whether a `--full-refresh` would discard rows it does not reload. An earlier failed run can leave
rows waiting to load. A full refresh discards them (the staged path drops the pipeline's pending
packages after its swap, the replace-only path drops the whole pipeline), so it must not run when
some of them belong to a resource this run does not reload (a narrowed or removed resource): the
position of that resource is already past those rows. Reads the pipeline's local packages only.
Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from typing import Any

from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["unreloaded_rows_refusal"]


def _waiting_resources(pipeline: Any) -> set[tuple[str, str]]:
    """(dlt source, resource) with rows in a package that was extracted or normalized, not loaded.

    Rows of a nested table come with rows of its root table, which records the resource. A package
    that cannot be read is left out: a full refresh is also how a broken pipeline folder is repaired.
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
                        if name and not table.startswith("_dlt"):
                            waiting.add((schema.name, name))
            except Exception as exc:
                logger.debug("pending_package_unreadable", error_type=type(exc).__name__)
    return waiting


def unreloaded_rows_refusal(pipeline: Any, source: Any, source_name: str) -> str | None:
    """Why *source_name* must not be fully refreshed now, or None.

    Refuses only on what can be read: if dlt cannot say what is waiting, the refresh runs as before.
    """
    try:
        selected = set(source.selected_resources)
        waiting = [
            (origin, name) for origin, name in _waiting_resources(pipeline) if name not in selected
        ]
        others = sorted({origin for origin, _name in waiting if origin != source.schema.name})
    except Exception as exc:
        logger.debug("pending_packages_unreadable", error_type=type(exc).__name__)
        return None
    if not waiting:
        return None
    lost = sorted({name for _origin, name in waiting})
    message = (
        f"Source '{source_name}' was not fully refreshed: rows from an earlier failed sync are "
        f"still waiting to load for {', '.join(lost)}, which this full refresh does not reload and "
        f"would discard. Nothing was changed. Run `dango sync {source_name}` without "
        "--full-refresh so they load, then run the full refresh again. A full refresh that "
        f"includes {', '.join(lost)} also works."
    )
    if others:
        # a shared pipeline_name: a sync of this source would load them into this source's schema
        message += (
            f" These rows were extracted by the dlt source {', '.join(others)}: if another source in "
            "sources.yml uses the same pipeline_name, sync that source instead, so they load into "
            "its own schema."
        )
    return message
