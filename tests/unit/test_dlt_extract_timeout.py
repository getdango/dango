"""tests/unit/test_dlt_extract_timeout.py

A sync has no time limit of its own: the process that started it stops it at its limit with a stop
signal, which reaches the extract as an interrupt wrapped in dlt's `PipelineStepFailed`. The extract
retry must not try again after it. Ordinary extract errors still retry as before.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import dlt
import pytest
from dlt.pipeline.exceptions import PipelineStepFailed

from dango.ingestion.dlt_runner import DltPipelineRunner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def pipeline_for(tmp_path: Any) -> Any:
    return dlt.pipeline(
        pipeline_name="tmo",
        destination=dlt.destinations.duckdb(credentials=str(tmp_path / "w.duckdb")),
        dataset_name="raw_tmo",
    )


def failing_source(calls: list[int], error: Exception) -> Any:
    @dlt.resource(name="events", write_disposition="append")
    def events() -> Any:
        calls.append(1)
        raise error
        yield  # makes this a generator

    return events


def failing_interrupt(calls: list[int]) -> Any:
    @dlt.resource(name="events", write_disposition="append")
    def events() -> Any:
        calls.append(1)
        raise KeyboardInterrupt
        yield  # makes this a generator

    return events


class TestExtractRetry:
    def test_a_stop_signal_during_extract_is_not_retried(self, tmp_path: Any) -> None:
        calls: list[int] = []
        runner = DltPipelineRunner(tmp_path)
        pipeline = pipeline_for(tmp_path)
        with patch("dango.ingestion.dlt_runner.time.sleep") as slept:
            with pytest.raises(KeyboardInterrupt):
                runner._run_extract_with_retry(pipeline, failing_interrupt(calls))
        assert len(calls) == 1
        slept.assert_not_called()

    def test_an_ordinary_error_still_retries_with_the_same_backoff(self, tmp_path: Any) -> None:
        calls: list[int] = []
        runner = DltPipelineRunner(tmp_path)
        pipeline = pipeline_for(tmp_path)
        with patch("dango.ingestion.dlt_runner.time.sleep") as slept:
            with pytest.raises(PipelineStepFailed):
                runner._run_extract_with_retry(
                    pipeline, failing_source(calls, RuntimeError("api said no"))
                )
        assert len(calls) == 3
        assert [c.args[0] for c in slept.call_args_list] == [2, 4]
