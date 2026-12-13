"""dango/ingestion/run_packages.py

Which waiting load packages are this run's. dlt's `load()` loads every package that waits
(normalized, not loaded), oldest load id first, an earlier failed run's included. What that load
does to each table is read by `waiting_packages.read_load_plan()`.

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

from typing import Any

from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["RunLoadIds", "run_load_ids"]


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
