"""tests/unit/test_run_packages.py

The pure parts of `run_packages`: this run's load ids from dlt's ExtractInfo (`RunLoadIds` over a
fake pipeline that records steps the way dlt's trace does), and the fallback to the
run's combined count when per-package counts or the waiting packages cannot be read. The real-dlt
cases are in test_pending_packages_per_package.py.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from dango.ingestion.run_packages import RunLoadIds, rows_after_load, run_load_ids

pytestmark = pytest.mark.unit


class _Norm:
    row_counts = {"dims": 2, "_dlt_pipeline_state": 1}

    def __init__(self, metrics: Any) -> None:
        self.metrics = metrics


def test_rows_after_load_falls_back_to_the_combined_count():
    """No per-package metrics, or packages that cannot be read: the run's total, as before."""

    class Unreadable:
        def list_normalized_load_packages(self) -> Any:
            raise OSError("disk")

    assert rows_after_load(Unreadable(), _Norm({})) == {"dims": 2}
    assert rows_after_load(Unreadable(), _Norm(None)) == {"dims": 2}
    metrics = {"1.0": [{"table_metrics": {"dims": type("M", (), {"items_count": 0})()}}]}
    assert rows_after_load(Unreadable(), _Norm(metrics)) == {"dims": 2}


def test_this_runs_load_ids_come_from_dlts_extract_info():
    assert run_load_ids(SimpleNamespace(loads_ids=["2.0", "3.0"])) == {"2.0", "3.0"}
    assert run_load_ids(None) is None
    assert run_load_ids(SimpleNamespace(loads_ids=None)) is None
    assert run_load_ids(SimpleNamespace(loads_ids=[1.0])) is None


class _Pipeline:
    """Records each extract call as a trace step, as dlt's `with_runtime_trace` does."""

    def __init__(self, traced: bool = True) -> None:
        self.config = SimpleNamespace(enable_runtime_trace=traced)
        self._last_trace = SimpleNamespace(steps=[]) if traced else None

    def step(self, name: str, info: Any) -> None:
        if self._last_trace is not None:
            self._last_trace.steps.append(SimpleNamespace(step=name, step_info=info))


def _made(pipeline: Any, extract: Any) -> RunLoadIds:
    made = RunLoadIds()
    pipeline.extract = extract
    try:
        made.extract(pipeline, "source")
    except (RuntimeError, KeyboardInterrupt):
        pass
    return made


def test_ids_of_a_step_that_returned_and_of_one_that_raised_after_dlt_recorded_it():
    pipeline = _Pipeline()

    def ok(_source: Any) -> Any:
        info = SimpleNamespace(loads_ids=["1.0"])
        pipeline.step("extract", info)
        return info

    def committed_then_interrupted(_source: Any) -> Any:
        pipeline.step("extract", SimpleNamespace(loads_ids=["2.0"]))
        raise KeyboardInterrupt

    made = _made(pipeline, ok)
    pipeline.extract = committed_then_interrupted
    with pytest.raises(KeyboardInterrupt):
        made.extract(pipeline, "source")

    assert made.ids == {"1.0", "2.0"}


def test_ids_dlt_names_in_its_own_step_failure():
    class StepFailed(RuntimeError):  # stands in for dlt's PipelineStepFailed
        step_info = SimpleNamespace(loads_ids=["3.0"])

    def failed(_source: Any) -> Any:
        raise StepFailed("extract failed")

    assert _made(_Pipeline(), failed).ids == {"3.0"}


def test_a_call_that_raised_before_dlt_ran_made_nothing():
    def never_ran(_source: Any) -> Any:
        raise RuntimeError("before dlt")

    assert _made(_Pipeline(), never_ran).ids == frozenset()


@pytest.mark.parametrize("case", ["no trace", "step without ids", "another step"])
def test_ids_that_cannot_be_told_make_the_whole_run_unknown(case: str):
    pipeline = _Pipeline(traced=case != "no trace")

    def raised(_source: Any) -> Any:
        pipeline.step("normalize" if case == "another step" else "extract", None)
        raise RuntimeError("cut")

    made = _made(pipeline, raised)
    pipeline.extract = lambda _source: SimpleNamespace(loads_ids=["4.0"])
    made.extract(pipeline, "source")

    assert made.ids is None
