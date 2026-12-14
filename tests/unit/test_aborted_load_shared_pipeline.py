"""tests/unit/test_aborted_load_shared_pipeline.py

B05 with two sources on one dlt pipeline: the aborted-load stop is in the shared pipeline folder, so
it stops both, and their full refresh is refused while they share it (`pipeline_claims.py`). The
refusal names the ways on that work there, and each is followed here. Real dlt, real DuckDB.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import dlt
import pytest

from dango.ingestion import aborted_load
from dango.ingestion.aborted_load import ABORTED_LOAD_ERROR_TYPE, MARKER, AbortedLoad
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.dlt_state_projects import entry, write_sources
from tests.factories.dlt_state_projects import project as state_project
from tests.factories.empty_guard_runs import ids as table_ids
from tests.factories.empty_guard_runs import sync as sync_method

pytestmark = pytest.mark.unit


def _one_table(dlt_name: str, count: int) -> Any:
    @dlt.resource(name="orders", write_disposition="append")
    def orders(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, count + 1))

    @dlt.source(name=dlt_name)
    def src() -> Any:
        return [orders]

    return src()


@pytest.mark.parametrize("way", ["rename", "delete"])
def test_a_shared_pipeline_names_the_ways_on_that_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """The stop is in the shared folder, so it stops both sources, and their full refresh is
    refused while they share it. The text names the two ways on, and each works."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))
    shared = {"pipeline_name": "shared"}
    root = state_project(tmp_path, "p", entry("first", **shared), entry("second", **shared))
    runner = DltPipelineRunner(root)
    for name, dlt_name in (("first", "one"), ("second", "two")):
        result = sync_method(runner, "native", name, _one_table(dlt_name, 3), native=shared)
        assert result["status"] == "success"
    folder = runner._pipeline_dir("shared")
    aborted_load.write_marker(folder, AbortedLoad(("1.5",), ("orders",), ("items",), True))

    refused = sync_method(runner, "native", "first", _one_table("one", 4), native=shared)
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    text = " ".join(refused["error"].split())
    assert "source 'second' uses too" in text and "own pipeline_name" in text
    assert "--full-refresh` for each of 'first', 'second', the one that keeps" in text
    assert str(folder / MARKER) in text
    blocked = sync_method(
        runner, "native", "first", _one_table("one", 4), native=shared, full_refresh=True
    )
    assert blocked["status"] == "failed" and "was not fully refreshed" in blocked["error"]

    if way == "rename":
        own = {"pipeline_name": "first_own"}
        write_sources(root, entry("first", **own), entry("second", **shared))
        # the source that keeps the shared name first (A13 then sees 'first' rows as its own)
        for name, dlt_name, native in (("second", "two", shared), ("first", "one", own)):
            result = sync_method(
                runner, "native", name, _one_table(dlt_name, 4), native=native, full_refresh=True
            )
            assert result["status"] == "success"
    else:
        own = shared
        (folder / MARKER).unlink()
    assert not (folder / MARKER).exists()
    for name, dlt_name, native in (("first", "one", own), ("second", "two", shared)):
        result = sync_method(runner, "native", name, _one_table(dlt_name, 5), native=native)
        assert result["status"] == "success"
        assert table_ids(runner, name, "orders") == [1, 2, 3, 4, 5]
