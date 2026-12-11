"""tests/unit/test_pending_packages_per_package.py

A sync loads every package still waiting from an earlier failed run, oldest first, before its own.
For a replace table the package loaded last decides what the table holds, so the empty-replace guard
counts that package's rows, not the run's total (A07). When the guard refuses, only the packages this
run made are dropped, even if listing the waiting packages failed when the run began (A06).
Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

import time
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.ingestion import dlt_runner
from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, ids, sync

pytestmark = pytest.mark.unit

NAME = "pk"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def shop(dims: list[int], facts: int = 3) -> Any:
    """`dims` (replace: these ids) and `facts` (append, incremental: ids 1..facts)."""

    @dlt.resource(name="dims", write_disposition="replace")
    def _dims() -> Any:
        yield from ({"id": i} for i in dims)

    @dlt.resource(name="facts", write_disposition="append")
    def _facts(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, facts + 1))

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_dims, _facts]

    return _src()


def pending() -> list[str]:
    pipeline = dlt.attach(NAME)
    return sorted(
        [*pipeline.list_extracted_load_packages(), *pipeline.list_normalized_load_packages()]
    )


def failed_at(step: str, runner: DltPipelineRunner, method: str, src: Any) -> None:
    """A sync that fails at *step* and leaves its package waiting (extracted or normalized)."""
    target = (
        patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("broke"))
        if step == "load"
        else patch.object(dlt.Pipeline, "normalize", side_effect=RuntimeError("broke"))
    )
    with target, pytest.raises(RuntimeError, match="broke"):
        sync(runner, method, NAME, src)
    assert pending()


def refused_as_empty(result: dict[str, Any]) -> None:
    assert result["status"] == "failed", result
    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert "dims" in result["error"]


# --- A07: the package loaded last decides a replace table -----------------------------------


@pytest.mark.parametrize("method", METHODS)
def test_an_older_package_with_rows_does_not_hide_an_empty_result(tmp_path: Any, method: str):
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    failed_at("normalize", runner, method, shop([4, 5]))  # waits, extracted only

    result = sync(runner, method, NAME, shop([]))

    refused_as_empty(result)
    assert ids(runner, NAME, "dims") == [1, 2, 3]  # never emptied, not even for a while
    # the older package still waits, and loads with the next good run
    assert sync(runner, method, NAME, shop([6, 7]))["status"] == "success"
    assert ids(runner, NAME, "dims") == [6, 7]
    assert ids(runner, NAME, "facts") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("older", [[4, 5], []], ids=["older-rows", "older-empty"])
def test_control_the_newest_package_with_rows_loads(tmp_path: Any, method: str, older: list[int]):
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    failed_at("normalize", runner, method, shop(older))

    result = sync(runner, method, NAME, shop([6, 7]))

    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "dims") == [6, 7]
    assert not pending()


@pytest.mark.parametrize("method", METHODS)
def test_control_an_asked_for_empty_result_still_loads(tmp_path: Any, method: str):
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    failed_at("normalize", runner, method, shop([4, 5]))

    result = sync(runner, method, NAME, shop([]), allow_empty_replace=True)

    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "dims") == []


# --- A06: only this run's packages are dropped ----------------------------------------------


def first_listing_fails() -> Any:
    real = dlt_runner._pending_package_ids
    calls = {"n": 0}

    def listing(pipeline: Any) -> Any:
        calls["n"] += 1
        return None if calls["n"] == 1 else real(pipeline)

    return patch.object(dlt_runner, "_pending_package_ids", side_effect=listing)


def ids_unknown() -> Any:
    """dlt does not say which load ids this run's extract made."""
    return patch.object(dlt_runner, "run_load_ids", return_value=None)


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("told_by", ["load ids", "clock"])
def test_a_failed_first_listing_does_not_drop_an_older_package(
    tmp_path: Any, method: str, told_by: str
):
    """This run's packages are told apart by the load ids its extract made; by time only without."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    failed_at("load", runner, method, shop([1, 2, 3], facts=5))  # facts 4 and 5 wait
    older = pending()

    with first_listing_fails(), ids_unknown() if told_by == "clock" else nullcontext():
        result = sync(runner, method, NAME, shop([], facts=5))

    refused_as_empty(result)
    assert pending() == older  # this run's package is gone, the older one stays
    assert sync(runner, method, NAME, shop([1, 2, 3], facts=5))["status"] == "success"
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5]  # loaded once
    assert ids(runner, NAME, "dims") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
def test_a_clock_step_does_not_mix_up_this_runs_package(tmp_path: Any, method: str):
    """The clock 2 minutes ahead at the run's start: this run's package is still known as its own."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    ahead = SimpleNamespace(time=lambda: time.time() + 120, sleep=time.sleep)

    with first_listing_fails(), patch.object(dlt_runner, "time", ahead):
        result = sync(runner, method, NAME, shop([], facts=5))  # facts 4 and 5 are new

    refused_as_empty(result)
    assert pending() == []
    assert sync(runner, method, NAME, shop([1, 2, 3], facts=5))["status"] == "success"
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5]  # once
    assert ids(runner, NAME, "dims") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
def test_when_no_listing_works_this_runs_package_is_still_dropped(tmp_path: Any, method: str):
    """Deleted by its load ids (no listing needed) and the state put back; the older one stays."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    failed_at("load", runner, method, shop([1, 2, 3], facts=5))
    older = pending()

    with patch.object(dlt_runner, "_pending_package_ids", return_value=None):
        result = sync(runner, method, NAME, shop([], facts=6))  # facts 6 is new

    refused_as_empty(result)
    assert pending() == older
    # a later run that leaves dims out must not load an emptying package of the refused run
    narrowed = sync(runner, method, NAME, shop([], facts=6).with_resources("facts"))
    assert narrowed["status"] == "success", narrowed.get("error")
    assert ids(runner, NAME, "dims") == [1, 2, 3]
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]  # each once


@pytest.mark.parametrize("method", METHODS)
def test_when_nothing_can_be_dropped_the_package_and_its_state_stay(tmp_path: Any, method: str):
    """No listing and no load ids: nothing is dropped and the new state stays (they match)."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    failed_at("load", runner, method, shop([1, 2, 3], facts=5))
    older = pending()

    with patch.object(dlt_runner, "_pending_package_ids", return_value=None), ids_unknown():
        result = sync(runner, method, NAME, shop([], facts=6))  # facts 6 is new

    refused_as_empty(result)
    assert set(older) < set(pending())
    assert ids(runner, NAME, "dims") == [1, 2, 3]
    assert sync(runner, method, NAME, shop([1, 2, 3], facts=6))["status"] == "success"
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]  # each once: the state matched
    assert ids(runner, NAME, "dims") == [1, 2, 3]


# --- the same count under the lock, nested tables, and what is not known --------------------


def counts_before_the_run_fail(calls: list[str]) -> Any:
    """The counts before extract fail (the total, then per table); the ones after work."""
    real = DltPipelineRunner._get_source_table_rows

    def counting(self: DltPipelineRunner, *args: Any, **kwargs: Any) -> Any:
        calls.append("count")
        return None if len(calls) <= 2 else real(self, *args, **kwargs)

    return patch.object(DltPipelineRunner, "_get_source_table_rows", counting)


@pytest.mark.parametrize("method", METHODS)
def test_the_count_under_the_lock_also_counts_per_package(tmp_path: Any, method: str):
    """The count before the run failed (another writer): the recount under the lock decides."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    failed_at("normalize", runner, method, shop([4, 5]))

    calls: list[str] = []
    recount = DltPipelineRunner._recount_under_lock
    with (
        counts_before_the_run_fail(calls),
        patch.object(
            DltPipelineRunner, "_recount_under_lock", autospec=True, side_effect=recount
        ) as recounted,
    ):
        result = sync(runner, method, NAME, shop([]))

    assert recounted.called  # the refusal came from the count under the lock
    refused_as_empty(result)
    assert ids(runner, NAME, "dims") == [1, 2, 3]


def nested(kids: list[list[int]]) -> Any:
    """`dims` (replace) with a nested `dims__kids` table; one dims row per entry of *kids*."""

    @dlt.resource(name="dims", write_disposition="replace")
    def _dims() -> Any:
        yield from ({"id": i, "kids": k} for i, k in enumerate(kids, start=1))

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_dims]

    return _src()


@pytest.mark.parametrize("method", METHODS)
def test_a_nested_table_the_last_package_empties_is_refused(tmp_path: Any, method: str):
    """dlt replaces the whole table chain: dims keeps rows but dims__kids would be emptied."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, nested([[1, 2], [3]]))["status"] == "success"
    failed_at("normalize", runner, method, nested([[4], [5]]))

    result = sync(runner, method, NAME, nested([[], []]))

    assert result["status"] == "failed", result
    assert "dims__kids" in result["error"]
    assert count_of(runner, "dims__kids") == 3


def count_of(runner: DltPipelineRunner, table: str) -> int:
    import duckdb

    con = duckdb.connect(str(runner.duckdb_path), read_only=True)
    try:
        return con.execute(f'SELECT count(*) FROM "raw_{NAME}"."{table}"').fetchone()[0]
    finally:
        con.close()
