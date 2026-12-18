"""tests/unit/test_empty_guard_concurrent_writer.py

A replace sync that starts while another process writes to the warehouse never empties a table: real
dlt, real DuckDB and a real second process, through `_run_dlt_native_source` and `_run_dlt_source`.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import dlt
import duckdb
import pytest

from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.duckdb_holder import Writer, writing_elsewhere
from tests.factories.empty_guard_runs import METHODS, count, ids, resource, sync

NAME = "rep"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch, tmp_path):
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def replace_source(rows: list[dict[str, Any]]) -> Any:
    @dlt.source(name="single")
    def _src():
        yield resource("t", rows, "replace")

    return _src()


def seeded(tmp_path, method) -> DltPipelineRunner:
    """A runner whose first sync loaded 5 rows into the replace table `t`."""
    runner = DltPipelineRunner(tmp_path)
    first = sync(runner, method, NAME, replace_source([{"id": i} for i in range(1, 6)]))
    assert first["status"] == "success", first.get("error")
    assert count(runner, NAME, "t") == 5
    return runner


def pending_packages(pipeline_name: str) -> list[str]:
    """Packages the pipeline has extracted or normalized but not loaded."""
    pipeline = dlt.attach(pipeline_name=pipeline_name)
    return [*pipeline.list_extracted_load_packages(), *pipeline.list_normalized_load_packages()]


@contextmanager
def counts_seen(runner: DltPipelineRunner):
    """Record every per-table row count the runner reads (None: it could not read one)."""
    seen: list[dict[str, int] | None] = []
    original = runner._get_source_table_rows

    def spy(*args: Any, **kwargs: Any) -> dict[str, int] | None:
        result = original(*args, **kwargs)
        seen.append(result)
        return result

    with patch.object(runner, "_get_source_table_rows", side_effect=spy):
        yield seen


@contextmanager
def released_once_extract_starts(runner: DltPipelineRunner, writer: Writer):
    """The other process finishes as soon as the sync starts extracting (after its first count)."""
    original = runner._run_extract_with_retry

    def extract(*args: Any, **kwargs: Any) -> Any:
        writer.release()
        return original(*args, **kwargs)

    with patch.object(runner, "_run_extract_with_retry", side_effect=extract):
        yield


@pytest.mark.unit
@pytest.mark.parametrize("method", METHODS)
class TestWriterFinishesBeforeTheLoad:
    """The usual case: a dbt run or another source's load holds the dbt lock when the sync starts."""

    def test_empty_result_is_refused_and_rows_kept(self, tmp_path, method):
        runner = seeded(tmp_path, method)
        with (
            writing_elsewhere(tmp_path, dbt_lock=True) as writer,
            counts_seen(runner) as seen,
            released_once_extract_starts(runner, writer),
        ):
            result = sync(runner, method, NAME, replace_source([]))

        assert seen and seen[0] is None  # the count before extract could not be read
        assert result["status"] == "failed", result
        assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
        assert "t: 5 rows" in result["error"]
        assert count(runner, NAME, "t") == 5

    def test_rows_still_load(self, tmp_path, method):
        runner = seeded(tmp_path, method)
        with (
            writing_elsewhere(tmp_path, dbt_lock=True) as writer,
            counts_seen(runner) as seen,
            released_once_extract_starts(runner, writer),
        ):
            result = sync(runner, method, NAME, replace_source([{"id": 7}, {"id": 8}]))

        assert seen and seen[0] is None
        assert result["status"] == "success", result.get("error")
        assert ids(runner, NAME, "t") == [7, 8]

    def test_checks_after_the_load_use_the_count_taken_under_the_lock(self, tmp_path, method):
        """A table found empty after the load fails the sync, as it does without the other writer."""
        runner = seeded(tmp_path, method)
        real_load = runner._load_with_lock

        def load_then_empty(*args: Any, **kwargs: Any) -> Any:
            info = real_load(*args, **kwargs)
            con = duckdb.connect(str(runner.duckdb_path))
            try:
                con.execute(f'DELETE FROM "raw_{NAME}"."t"')
            finally:
                con.close()
            return info

        with (
            writing_elsewhere(tmp_path, dbt_lock=True) as writer,
            released_once_extract_starts(runner, writer),
            patch.object(runner, "_load_with_lock", side_effect=load_then_empty),
        ):
            result = sync(runner, method, NAME, replace_source([{"id": 7}]))

        assert result["status"] == "failed", result
        assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE

    def test_allow_empty_replace_still_empties(self, tmp_path, method):
        runner = seeded(tmp_path, method)
        with (
            writing_elsewhere(tmp_path, dbt_lock=True) as writer,
            released_once_extract_starts(runner, writer),
        ):
            result = sync(runner, method, NAME, replace_source([]), allow_empty_replace=True)

        assert result["status"] == "success", result.get("error")
        assert count(runner, NAME, "t") == 0


@pytest.mark.unit
@pytest.mark.parametrize("method", METHODS)
class TestWriterStillThereAtTheLoad:
    """A writer that does not take the dbt lock is still there when the sync holds it."""

    @pytest.mark.parametrize("rows", [[], [{"id": 7}]], ids=["empty", "with-rows"])
    def test_refused_at_once_with_rows_kept(self, tmp_path, method, rows):
        runner = seeded(tmp_path, method)
        with writing_elsewhere(tmp_path, dbt_lock=False):
            started = time.monotonic()
            result = sync(runner, method, NAME, replace_source(rows))
            elapsed = time.monotonic() - started

        assert result["status"] == "failed", result
        assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
        assert "could not read how many rows" in result["error"].lower()
        assert "again" in result["error"]
        # refused before dlt's load: not after the load's own lock retries (5 x 10 s)
        assert elapsed < 30
        assert count(runner, NAME, "t") == 5
        assert pending_packages(NAME) == []  # nothing of this run is left for a later load

    def test_next_sync_loads_once_the_writer_is_gone(self, tmp_path, method):
        runner = seeded(tmp_path, method)
        with writing_elsewhere(tmp_path, dbt_lock=False):
            refused = sync(runner, method, NAME, replace_source([{"id": 7}]))
        assert refused["status"] == "failed", refused

        result = sync(runner, method, NAME, replace_source([{"id": 7}]))
        assert result["status"] == "success", result.get("error")
        assert ids(runner, NAME, "t") == [7]


@pytest.mark.unit
@pytest.mark.parametrize("method", METHODS)
def test_first_sync_without_a_warehouse_file_loads(tmp_path, method):
    """No warehouse file yet: nothing to protect, so the first sync is not refused."""
    runner = DltPipelineRunner(tmp_path)
    assert not runner.duckdb_path.exists()
    result = sync(runner, method, NAME, replace_source([{"id": 1}]))
    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "t") == [1]


def cursor_source(upto: int) -> Any:
    """A replace table `t` with an incremental cursor on `u` (rows 1..upto)."""

    @dlt.resource(name="t", write_disposition="replace")
    def t(u=dlt.sources.incremental("u")):
        yield from [{"id": i, "u": i} for i in range(1, upto + 1)]

    @dlt.source(name="single")
    def _src():
        return t

    return _src()


def cursor_of(pipeline_name: str) -> Any:
    """The last value of the `u` cursor in the pipeline's saved state."""
    state = dlt.attach(pipeline_name=pipeline_name).state
    return state["sources"]["single"]["resources"]["t"]["incremental"]["u"]["last_value"]


@pytest.mark.unit
@pytest.mark.parametrize("method", METHODS)
def test_refusal_puts_the_cursor_back(tmp_path, method):
    """A refused sync must not leave the cursor moved on: the next sync would skip those rows."""
    runner = DltPipelineRunner(tmp_path)
    first = sync(runner, method, NAME, cursor_source(5))
    assert first["status"] == "success", first.get("error")
    assert cursor_of(NAME) == 5

    with writing_elsewhere(tmp_path, dbt_lock=False):
        refused = sync(runner, method, NAME, cursor_source(9))

    assert refused["status"] == "failed", refused
    assert refused["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert cursor_of(NAME) == 5
    assert count(runner, NAME, "t") == 5


@pytest.mark.unit
@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("rows", [[], [{"id": 7}]], ids=["empty", "with-rows"])
def test_writer_finishes_while_the_sync_waits_for_the_lock(tmp_path, method, rows):
    """The count must happen after the lock is taken, not while the sync is still waiting for it."""
    runner = seeded(tmp_path, method)
    real_load = runner._load_with_lock
    timers: list[threading.Timer] = []

    with writing_elsewhere(tmp_path, dbt_lock=True) as writer:

        def load_once_the_writer_leaves(*args: Any, **kwargs: Any) -> Any:
            # the writer still holds the dbt lock here and leaves about 2 s later
            timer = threading.Timer(2.0, writer.release)
            timers.append(timer)
            timer.start()
            return real_load(*args, **kwargs)

        with patch.object(runner, "_load_with_lock", side_effect=load_once_the_writer_leaves):
            result = sync(runner, method, NAME, replace_source(rows))
        for timer in timers:
            timer.join()

    assert timers, "the sync never reached the load"
    if rows:
        assert result["status"] == "success", result.get("error")
        assert ids(runner, NAME, "t") == [7]
    else:
        assert result["status"] == "failed", result
        assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
        assert "t: 5 rows" in result["error"]
        assert count(runner, NAME, "t") == 5
