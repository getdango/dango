"""dango/ingestion/committed_load.py

Tell whether everything one sync run normalized is committed, so a later failure keeps the new state.
Level 1 module (standard library only).
"""

from __future__ import annotations

import logging
from typing import Any

_logger = logging.getLogger(__name__)


def _fully_loaded(package: Any) -> bool:
    """dlt marked the package ``loaded`` (not ``aborted``) and none of its jobs failed."""
    return bool(package.state == "loaded" and not package.jobs.get("failed_jobs"))


def _replace_state_carries_over(source: Any, pipeline: Any) -> bool:
    """True when the resource behind a replace table keeps its state into the next run.

    dlt clears a resource's state before extracting it only when its ``write_disposition`` is the
    string ``"replace"``. With the dict form (or a table-level hint) the cursor carries over, so
    keeping it after a failed run would leave that run's rows out of the table's next replacement.
    """
    holding_state = {
        name
        for source_state in pipeline.state.get("sources", {}).values()
        for name, value in source_state.get("resources", {}).items()
        if value
    }
    for schema in pipeline.schemas.values():
        for table in schema.tables.values():
            name = table.get("resource")
            if table.get("write_disposition") != "replace" or name not in holding_state:
                continue
            resource = source.selected_resources.get(name)
            if resource is not None and resource.write_disposition != "replace":
                return True
    return False


class RunLoad:
    """The load packages one sync run normalized, and which of them dlt committed.

    "Committed" is claimed only when it can be shown for every one of them. A package that is
    still pending, was aborted (a job failed terminally, even if other jobs wrote their rows), has
    failed jobs, or cannot be read leaves the answer at no, and the caller does what it did before.
    """

    def __init__(self, source: Any, packages_before: frozenset[str] | None) -> None:
        self._source = source
        self._before = packages_before
        self._ids: set[str] = set()
        self._committed: set[str] = set()
        self._unknown = packages_before is None

    def normalized(self, pending: frozenset[str] | None) -> None:
        """Note the packages waiting after a normalize step (``None``: dlt could not say)."""
        if pending is None or self._before is None:
            self._unknown = True
        else:
            self._ids |= pending - self._before

    def loaded(self, load_info: Any) -> None:
        """Note what a load that returned committed.

        Needed beside the on-disk check: pruning removes all but the newest loaded package, and
        an error raised after the load (a Metabase restart) loses the returned ``load_info``.
        """
        try:
            self._committed |= {p.load_id for p in load_info.load_packages if _fully_loaded(p)}
        except Exception as exc:
            _logger.debug("load_package_outcome_unreadable: %s", type(exc).__name__)

    def committed(self, pipeline: Any) -> bool:
        """True when all of this run's packages are committed and the new state is safe to keep.

        Never raises: it is asked while another error is being handled.
        """
        if self._unknown or not self._ids:
            return False
        try:
            for load_id in self._ids - self._committed:
                # the error came from inside the load: ask what dlt wrote to disk
                if not _fully_loaded(pipeline.get_load_package_info(load_id)):
                    return False
            return not _replace_state_carries_over(self._source, pipeline)
        except Exception as exc:
            _logger.debug("load_package_outcome_unreadable: %s", type(exc).__name__)
            return False
