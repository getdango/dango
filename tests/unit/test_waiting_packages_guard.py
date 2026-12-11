"""tests/unit/test_waiting_packages_guard.py

dlt loads every waiting package, whatever the current run selects. A package an interrupted or
killed sync left behind that empties a replace table must therefore be refused even when this run
does not select that table (review O2), and the refusal must name the ways on. Runs that load
correctly today keep loading. Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import duckdb
import pytest

from dango.ingestion import dlt_runner
from dango.ingestion.dlt_runner import (
    EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
    DltPipelineRunner,
    _warehouse_destination,
)
from tests.factories.empty_guard_runs import METHODS, ids, sync

pytestmark = pytest.mark.unit

NAME = "wq"
_real_normalize = dlt.Pipeline.normalize


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def shop(
    dims: list[int],
    facts: int = 3,
    kids: list[int] | None = None,
    dims_format: str | None = None,
) -> Any:
    """`dims` (replace: these ids, each with *kids* as a nested table) and `facts` (append, 1..facts)."""
    hints = {"file_format": dims_format} if dims_format else {}

    @dlt.resource(name="dims", write_disposition="replace", **hints)
    def _dims() -> Any:
        for i in dims:
            yield {"id": i} if kids is None else {"id": i, "kids": [{"k": k} for k in kids]}

    @dlt.resource(name="facts", write_disposition="append")
    def _facts(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, facts + 1))

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_dims, _facts]

    return _src()


def facts_only(facts: int = 6) -> Any:
    return shop([], facts=facts).with_resources("facts")


def pending() -> list[str]:
    pipeline = dlt.attach(NAME)
    return sorted(
        [*pipeline.list_extracted_load_packages(), *pipeline.list_normalized_load_packages()]
    )


def _interrupt_after(self: Any, *args: Any, **kwargs: Any) -> Any:
    _real_normalize(self, *args, **kwargs)
    raise KeyboardInterrupt


def _interrupt_before(self: Any, *args: Any, **kwargs: Any) -> Any:
    raise KeyboardInterrupt


def interrupted(runner: DltPipelineRunner, method: str, src: Any, when: str = "after") -> None:
    """Ctrl+C right after (or before) normalize: the run's package and state are kept."""
    stop = _interrupt_after if when == "after" else _interrupt_before
    with patch.object(dlt.Pipeline, "normalize", stop):
        result = sync(runner, method, NAME, src)
    assert result["status"] == "interrupted", result
    assert pending()


def left_by_another_process(runner: DltPipelineRunner, src: Any) -> None:
    """A package another process extracted and normalized, not loaded (as 1.0.14 leaves one).

    This process has no normalize counts for it: only the package on disk says what it holds.
    """
    pipeline = dlt.pipeline(
        pipeline_name=NAME,
        destination=_warehouse_destination(runner.duckdb_path),
        dataset_name=f"raw_{NAME}",
    )
    pipeline.extract(src)
    pipeline.normalize()
    assert pending()


def seeded(tmp_path: Any, method: str, kids: list[int] | None = None) -> DltPipelineRunner:
    runner = DltPipelineRunner(tmp_path)
    first = sync(runner, method, NAME, shop([1, 2, 3], kids=kids))
    assert first["status"] == "success", first.get("error")
    return runner


def refused(result: dict[str, Any], *tables: str) -> str:
    assert result["status"] == "failed", result
    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
    for table in tables:
        assert table in result["error"]
    return str(result["error"])


def names_the_ways_on(error: str) -> None:
    assert f"dango sync {NAME} --full-refresh" in error
    assert "--allow-empty-replace" in error
    assert "fails to load every time" in error


def count_of(runner: DltPipelineRunner, table: str) -> int:
    con = duckdb.connect(str(runner.duckdb_path), read_only=True)
    try:
        return con.execute(f'SELECT count(*) FROM "raw_{NAME}"."{table}"').fetchone()[0]
    finally:
        con.close()


# --- O2: waiting data that empties a table this run does not select --------------------------


@pytest.mark.parametrize("when", ["after", "before"])
@pytest.mark.parametrize("method", METHODS)
def test_an_interrupted_empty_package_is_refused_for_a_narrowed_run(
    tmp_path: Any, method: str, when: str
):
    runner = seeded(tmp_path, method)
    interrupted(runner, method, shop([], facts=5), when)

    result = sync(runner, method, NAME, facts_only())

    error = refused(result, "dims")
    assert "earlier sync" in error
    names_the_ways_on(error)
    assert ids(runner, NAME, "dims") == [1, 2, 3]
    assert ids(runner, NAME, "facts") == [1, 2, 3]  # nothing loaded


@pytest.mark.parametrize("method", METHODS)
def test_a_package_left_by_another_process_is_read_from_disk(tmp_path: Any, method: str):
    runner = seeded(tmp_path, method)
    left_by_another_process(runner, shop([], facts=5))

    result = sync(runner, method, NAME, facts_only())

    names_the_ways_on(refused(result, "dims"))
    assert ids(runner, NAME, "dims") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
def test_an_empty_jsonl_job_is_read_as_empty(tmp_path: Any, method: str):
    runner = seeded(tmp_path, method)
    left_by_another_process(runner, shop([], facts=5, dims_format="jsonl"))

    refused(sync(runner, method, NAME, facts_only()), "dims")
    assert ids(runner, NAME, "dims") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
def test_a_job_that_cannot_be_read_is_refused_with_the_ways_on(tmp_path: Any, method: str):
    runner = seeded(tmp_path, method)
    left_by_another_process(runner, shop([], facts=5))
    (job,) = Path(tmp_path / "dlt_data").rglob("normalized/*/new_jobs/dims.*")
    job.rename(job.with_name(job.name.replace("insert_values", "weird")))

    error = refused(sync(runner, method, NAME, facts_only()), "dims")
    assert f"dango sync {NAME} --full-refresh" in error
    assert "fails to load every time" in error
    assert ids(runner, NAME, "dims") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
def test_waiting_packages_that_cannot_be_read_refuse_before_anything_loads(
    tmp_path: Any, method: str
):
    runner = seeded(tmp_path, method)
    with patch.object(dlt.Pipeline, "get_load_package_info", side_effect=OSError("locked")):
        result = sync(runner, method, NAME, shop([4], facts=5))

    error = refused(result)
    assert "Could not read the data waiting to load" in error
    assert f"dango sync {NAME} --full-refresh" in error
    assert ids(runner, NAME, "dims") == [1, 2, 3]
    assert ids(runner, NAME, "facts") == [1, 2, 3]
    # nothing was lost: the next sync loads this run's rows once
    assert sync(runner, method, NAME, shop([4], facts=5))["status"] == "success"
    assert ids(runner, NAME, "dims") == [4]
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("method", METHODS)
def test_a_nested_table_the_waiting_package_empties_is_refused(tmp_path: Any, method: str):
    """The waiting package writes dims rows but no kids: dlt replaces the chain, kids ends empty."""
    runner = seeded(tmp_path, method, kids=[1, 2])
    left_by_another_process(runner, shop([4, 5], facts=5, kids=[]))

    result = sync(runner, method, NAME, facts_only())

    refused(result, "dims__kids")
    assert count_of(runner, "dims__kids") == 6
    assert ids(runner, NAME, "dims") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
def test_a_table_a_dlt_refresh_mode_truncates_is_refused(tmp_path: Any, method: str):
    """A package made with dlt's `refresh="drop_data"` empties `facts` (append) before loading."""
    runner = seeded(tmp_path, method)
    pipeline = dlt.pipeline(
        pipeline_name=NAME,
        destination=_warehouse_destination(runner.duckdb_path),
        dataset_name=f"raw_{NAME}",
    )

    @dlt.resource(name="facts", write_disposition="append")
    def _no_facts() -> Any:
        yield from ()

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_no_facts]

    pipeline.extract(_src(), refresh="drop_data")
    pipeline.normalize()

    result = sync(runner, method, NAME, shop([1, 2, 3]).with_resources("dims"))

    refused(result, "facts")
    assert ids(runner, NAME, "facts") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
def test_the_count_under_the_lock_reads_the_waiting_packages(tmp_path: Any, method: str):
    """The count before the run failed (another writer): the count under the lock refuses."""
    runner = seeded(tmp_path, method)
    interrupted(runner, method, shop([], facts=5))
    real = DltPipelineRunner._get_source_table_rows
    calls: list[int] = []

    def first_counts_fail(self: DltPipelineRunner, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return None if len(calls) == 1 else real(self, *args, **kwargs)

    with patch.object(DltPipelineRunner, "_get_source_table_rows", first_counts_fail):
        result = sync(runner, method, NAME, facts_only())

    assert len(calls) >= 2  # counted again under the lock
    refused(result, "dims")
    assert ids(runner, NAME, "dims") == [1, 2, 3]


def test_the_retry_without_a_failing_resource_reads_the_waiting_packages(tmp_path: Any):
    """Registry method: the retry leaves the failing `dims` out and must not load its empty package."""
    runner = seeded(tmp_path, "dlt")
    interrupted(runner, "dlt", shop([], facts=5))

    @dlt.resource(name="dims", write_disposition="replace")
    def _broken() -> Any:
        raise RuntimeError("Error in dims: upstream API error")
        yield  # pragma: no cover

    @dlt.resource(name="facts", write_disposition="append")
    def _facts(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, 7))

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_broken, _facts]

    result = sync(runner, "dlt", NAME, _src())

    refused(result, "dims")
    assert ids(runner, NAME, "dims") == [1, 2, 3]


def test_the_retry_reads_the_waiting_packages_when_the_source_has_no_replace_left(tmp_path: Any):
    """The source no longer has `dims` at all (a changed source): its waiting empty job still loads."""
    runner = seeded(tmp_path, "dlt")
    interrupted(runner, "dlt", shop([], facts=5))

    @dlt.resource(name="broken", write_disposition="append")
    def _broken() -> Any:
        raise RuntimeError("Error in broken: upstream API error")
        yield  # pragma: no cover

    @dlt.resource(name="facts", write_disposition="append")
    def _facts(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, 7))

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_broken, _facts]

    result = sync(runner, "dlt", NAME, _src())

    refused(result, "dims")
    assert ids(runner, NAME, "dims") == [1, 2, 3]


# --- the ways on ------------------------------------------------------------------------------


@pytest.mark.parametrize("method", METHODS)
def test_after_the_refusal_a_sync_with_the_table_loads_everything_once(tmp_path: Any, method: str):
    runner = seeded(tmp_path, method)
    interrupted(runner, method, shop([], facts=5))
    refused(sync(runner, method, NAME, facts_only()), "dims")

    result = sync(runner, method, NAME, shop([7, 8], facts=6))

    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "dims") == [7, 8]
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]
    assert not pending()


@pytest.mark.parametrize("method", METHODS)
def test_after_the_refusal_allow_empty_replace_empties_the_table(tmp_path: Any, method: str):
    runner = seeded(tmp_path, method)
    interrupted(runner, method, shop([], facts=5))

    result = sync(runner, method, NAME, facts_only(), allow_empty_replace=True)

    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "dims") == []
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("narrowed", [False, True], ids=["every-resource", "narrowed"])
def test_after_the_refusal_a_full_refresh_discards_the_waiting_data(
    tmp_path: Any, method: str, narrowed: bool
):
    """The way on when the waiting data fails to load every time. A narrowed refresh is not refused
    for the unselected `dims`: its waiting job holds no rows, so discarding it loses nothing."""
    runner = seeded(tmp_path, method)
    interrupted(runner, method, shop([], facts=5))
    refused(sync(runner, method, NAME, facts_only()), "dims")

    src = facts_only() if narrowed else shop([7, 8], facts=6)
    result = sync(runner, method, NAME, src, full_refresh=True)

    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "dims") == ([1, 2, 3] if narrowed else [7, 8])
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]
    assert not pending()
    # and the next plain narrowed sync loads normally
    assert sync(runner, method, NAME, facts_only())["status"] == "success"
    assert ids(runner, NAME, "dims") == ([1, 2, 3] if narrowed else [7, 8])


# --- no-regression controls -------------------------------------------------------------------


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("when", ["after", "before"])
def test_control_a_newer_run_with_rows_supersedes_the_empty_package(
    tmp_path: Any, method: str, when: str
):
    runner = seeded(tmp_path, method)
    interrupted(runner, method, shop([], facts=5), when)

    result = sync(runner, method, NAME, shop([7, 8], facts=6))

    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "dims") == [7, 8]
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("leaver", ["interrupt", "another-process"])
def test_control_a_waiting_package_with_rows_loads_in_a_narrowed_run(
    tmp_path: Any, method: str, leaver: str
):
    runner = seeded(tmp_path, method)
    if leaver == "interrupt":
        interrupted(runner, method, shop([4, 5], facts=5))
    else:
        left_by_another_process(runner, shop([4, 5], facts=5))

    result = sync(runner, method, NAME, facts_only())

    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "dims") == [4, 5]
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("method", METHODS)
def test_control_the_same_run_still_refuses_with_the_old_text(tmp_path: Any, method: str):
    runner = seeded(tmp_path, method)
    interrupted(runner, method, shop([], facts=5))

    error = refused(sync(runner, method, NAME, shop([], facts=6)), "dims")

    assert "Sync would truncate 1 table(s)" in error
    assert ids(runner, NAME, "dims") == [1, 2, 3]


def appends(facts: int) -> Any:
    @dlt.resource(name="facts", write_disposition="append")
    def _facts(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, facts + 1))

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_facts]

    return _src()


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("waiting", [False, True], ids=["nothing-waiting", "append-waiting"])
def test_control_an_append_source_whose_count_fails_is_not_refused(
    tmp_path: Any, method: str, waiting: bool
):
    """No waiting replace data: a failed count before the run starts no new refusal."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, appends(3))["status"] == "success"
    if waiting:
        interrupted(runner, method, appends(5))

    with patch.object(DltPipelineRunner, "_get_source_table_rows", return_value=None):
        result = sync(runner, method, NAME, appends(6))

    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]


# --- #899's kept-package outcome: unknown run ids and no listing keep package and state ------


def _extract_setup_fails_once() -> Any:
    """dlt's `Extract()` set-up (before dlt's try: no PipelineStepFailed, no ids) raises once."""
    module = importlib.import_module("dlt.pipeline.pipeline")
    real = module.Extract
    calls: list[int] = []

    def factory(*args: Any, **kwargs: Any) -> Any:
        if not calls:
            calls.append(1)
            raise PermissionError("sharing violation")
        return real(*args, **kwargs)

    return patch.object(module, "Extract", factory)


@pytest.mark.parametrize("method", METHODS)
def test_kept_package_of_unknown_ids_is_checked_by_a_narrowed_run(
    tmp_path: Any, method: str
) -> None:
    """A refused run whose ids dlt cannot say, and whose pre-extract listing fails, keeps its
    package (dims empty, facts 4-5) and its state. A later narrowed run must not load that
    package and empty dims; a full run then loads every row once."""
    runner = seeded(tmp_path, method)
    with _extract_setup_fails_once(), patch.object(dlt_runner, "_listed", return_value=None):
        refused(sync(runner, method, NAME, shop([], facts=5)), "dims")
    kept = pending()
    assert len(kept) == 1

    names_the_ways_on(refused(sync(runner, method, NAME, facts_only()), "dims"))
    assert ids(runner, NAME, "dims") == [1, 2, 3]
    assert ids(runner, NAME, "facts") == [1, 2, 3]
    assert pending() == kept

    full = sync(runner, method, NAME, shop([7, 8], facts=6))
    assert full["status"] == "success", full.get("error")
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]
    assert ids(runner, NAME, "dims") == [7, 8]
    assert not pending()
