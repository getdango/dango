"""dango/ingestion/committed_load.py

Tell whether everything one sync run normalized is committed, so a later failure keeps the new state.
Level 1 module (standard library only).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

_logger = logging.getLogger(__name__)


def _fully_loaded(package: Any) -> bool:
    """dlt marked the package ``loaded`` (not ``aborted``) and none of its jobs failed."""
    return bool(package.state == "loaded" and not package.jobs.get("failed_jobs"))


def _feeding_chain(source: Any, resource: Any) -> Iterator[tuple[str, Any]]:
    """``(name, write_disposition)`` of *resource* and of every parent resource feeding it."""
    yield resource.name, resource.write_disposition
    pipe = resource._pipe  # missing in some other dlt: the caller then claims nothing
    while pipe.has_parent:
        pipe = pipe.parent
        # a parent the source does not expose has no known disposition (None)
        yield pipe.name, getattr(source.resources.get(pipe.name), "write_disposition", None)


def _state_beside_resources(pipeline: Any) -> dict[str, dict[str, Any]]:
    """Per source, the state kept outside its resources' (``dlt.current.source_state()``)."""
    found = {}
    for name, source_state in pipeline.state.get("sources", {}).items():
        own = {key: value for key, value in source_state.items() if key != "resources"}
        if own:
            found[name] = own
    return found


def _replace_state_carries_over(source: Any, pipeline: Any, beside_before: Any) -> bool:
    """True when what a replace table is built from may keep state into the next run.

    State beside the resources does not say which table it feeds, so any change to it during a run
    that loads a replace table counts (`beside_before` is None when it could not be read). dlt
    clears a resource's state before extracting it only when its ``write_disposition`` is the string
    ``"replace"``. With the dict form, a table-level hint, or a parent resource that is not replace,
    the cursor carries over, so keeping it after a failed run would leave that run's rows out of the
    table's next replacement.
    """
    replaced = [
        resource
        for schema in pipeline.schemas.values()
        for table in schema.tables.values()
        if table.get("write_disposition") == "replace"
        and (resource := source.selected_resources.get(table.get("resource"))) is not None
    ]
    if not replaced:
        return False
    if _state_beside_resources(pipeline) != beside_before:
        return True
    holding_state = {
        name
        for source_state in pipeline.state.get("sources", {}).values()
        for name, value in source_state.get("resources", {}).items()
        if value
    }
    return any(
        name in holding_state and disposition != "replace"
        for resource in replaced
        for name, disposition in _feeding_chain(source, resource)
    )


def _only_appends(source: Any, pipeline: Any) -> bool:
    """True when everything this source declares or has loaded is appended.

    Any other way of writing (replace, merge, scd2) can let a later load remove earlier rows, and
    where user code keeps the position it loads those from cannot be told.
    """
    declared = [resource.write_disposition for resource in source.selected_resources.values()]
    loaded = [
        table.get("write_disposition")
        for schema in pipeline.schemas.values()
        for name, table in schema.tables.items()
        if not name.startswith("_dlt")
    ]
    return all(disposition in (None, "append") for disposition in declared + loaded)


class RunLoad:
    """The load packages one sync run normalized, and which of them dlt committed.

    "Committed" is claimed only when it can be shown for every one of them. A package that is
    still pending, was aborted (a job failed terminally, even if other jobs wrote their rows), has
    failed jobs, or cannot be read leaves the answer at no; the caller then does what it did before.
    So does a source that is not `shipped` (its tables are defined by the user) unless it only
    appends, and a shipped one with a replace table whose position may carry over. Make it before
    the run extracts.
    """

    def __init__(
        self,
        source: Any,
        packages_before: frozenset[str] | None,
        pipeline: Any,
        *,
        shipped: bool = False,
    ) -> None:
        self._source = source
        self._shipped = shipped
        try:
            self._beside_before: Any = _state_beside_resources(pipeline)
        except Exception as exc:
            _logger.debug("pipeline_state_unreadable: %s", type(exc).__name__)
            self._beside_before = None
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
            if not self._shipped:
                return _only_appends(self._source, pipeline)
            return not _replace_state_carries_over(self._source, pipeline, self._beside_before)
        except Exception as exc:
            _logger.debug("load_package_outcome_unreadable: %s", type(exc).__name__)
            return False
