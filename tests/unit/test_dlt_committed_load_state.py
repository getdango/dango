"""tests/unit/test_dlt_committed_load_state.py

Once a load has committed, a later failure must not put the old incremental state back (the next sync
would append the same rows again). That holds for built-in connectors (`dlt`); a `dlt_native` source
restores the old state as before, and then plain syncs are stopped (N7); these tests take the stop
away (the way on without a full refresh) to show which state was kept. Real dlt pipelines against a local DuckDB file, both sync methods.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import dlt
import duckdb
import pytest
from dlt.destinations.exceptions import DatabaseTransientException
from dlt.destinations.insert_job_client import InsertValuesLoadJob

import dango.ingestion.dlt_runner as runner_module
from dango.config.models import DataSource, SourceType
from dango.exceptions import SyncTimeoutError
from dango.ingestion.aborted_load import ABORTED_LOAD_ERROR_TYPE, MARKER
from dango.ingestion.committed_load import RunLoad
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, ids, sync, take_stop

pytestmark = pytest.mark.unit

NAME = "ev"
LIFECYCLE = "dango.platform.common.metabase_lifecycle"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def source(
    count: int,
    *,
    extra: tuple[str, ...] = (),
    snap: Any = None,
    broken: str = "",
    name: str = NAME,
) -> Any:
    """Append + incremental table `events` (and one per `extra`) with ids 1..count.

    `snap` adds a table `snap` with that write disposition (a cursor for a dict or `"window"`,
    which is the string `"replace"` with a cursor);
    the resource named `broken` fails while extracting.
    """

    def tracked(table: str) -> Any:
        @dlt.resource(name=table, write_disposition="append")
        def rows(updated_at: Any = dlt.sources.incremental("updated_at", initial_value=0)) -> Any:
            if table == broken:
                raise ValueError(f"403 forbidden for resource {table}")
            for i in range(1, count + 1):
                # `u` repeats from row 4 on: a unique index on it fails the load job
                yield {"id": i, "updated_at": i, "u": i if i <= 3 else 1}

        return rows

    resources = [tracked(table) for table in ("events", *extra)]
    if snap == "replace":

        @dlt.resource(name="snap", write_disposition=snap)
        def fixed() -> Any:
            yield from [{"id": 1}, {"id": 2}]

        resources.append(fixed)
    elif snap is not None:
        disposition = "replace" if snap == "window" else snap

        @dlt.resource(name="snap", write_disposition=disposition)
        def window(updated_at: Any = dlt.sources.incremental("updated_at", initial_value=0)) -> Any:
            for i in range(1, count + 1):
                yield {"id": i, "updated_at": i}

        resources.append(window)

    @dlt.source(name=name)
    def _src() -> Any:
        return resources

    return _src()


def run(runner: DltPipelineRunner, method: str, src: Any, **kwargs: Any) -> dict[str, Any]:
    return sync(runner, method, NAME, src, **kwargs)


def cursor(table: str = "events", schema: str = NAME) -> Any:
    """The incremental cursor in the pipeline's local dlt state (None when there is none)."""
    path = Path(os.environ["DLT_DATA_DIR"]) / "pipelines" / NAME / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    resources = state.get("sources", {}).get(schema, {}).get("resources", {})
    return resources.get(table, {}).get("incremental", {}).get("updated_at", {}).get("last_value")


def backups() -> list[str]:
    root = Path(os.environ["DLT_DATA_DIR"]) / "pipelines"
    return sorted(p.name for p in root.iterdir() if "_backup_" in p.name)


def events(runner: DltPipelineRunner, table: str = "events") -> list[int]:
    return ids(runner, NAME, table)


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def seeded(tmp_path: Any, method: str, **kwargs: Any) -> DltPipelineRunner:
    runner = DltPipelineRunner(tmp_path)
    assert run(runner, method, source(3, **kwargs))["status"] == "success"
    return runner


def execute(runner: DltPipelineRunner, statement: str) -> None:
    con = duckdb.connect(str(runner.duckdb_path))
    try:
        con.execute(statement)
    finally:
        con.close()


def post_load_error() -> Any:
    return patch.object(DltPipelineRunner, "_extract_load_stats", side_effect=RuntimeError("post"))


@pytest.mark.parametrize("method", METHODS)
class TestFailureAfterCommit:
    def _assert_rows_arrive_once(
        self, runner: DltPipelineRunner, method: str, **kwargs: Any
    ) -> None:
        assert events(runner) == upto(5)
        assert cursor() == 5
        assert backups() == []
        assert run(runner, method, source(6, **kwargs))["status"] == "success"
        assert events(runner) == upto(6)

    def _assert_after_failure(self, runner: DltPipelineRunner, method: str, **kwargs: Any) -> None:
        """A built-in connector keeps the position; a `dlt_native` source restores it as before."""
        if method == "dlt":
            self._assert_rows_arrive_once(runner, method, **kwargs)
            return
        assert cursor() == 3
        take_stop(runner, NAME)
        assert run(runner, method, source(6, **kwargs))["status"] == "success"
        assert events(runner) == [1, 2, 3, 4, 4, 5, 5, 6]

    def test_error_after_the_load(self, tmp_path: Any, method: str) -> None:
        runner = seeded(tmp_path, method)
        # the failure is still reported, not swallowed
        with post_load_error(), pytest.raises(RuntimeError, match="post"):
            run(runner, method, source(5))
        self._assert_after_failure(runner, method)

    def test_timeout_while_metabase_restarts(self, tmp_path: Any, method: str) -> None:
        runner = seeded(tmp_path, method)
        with (
            patch(f"{LIFECYCLE}.stop_metabase_for_writes", return_value=True),
            patch(f"{LIFECYCLE}.start_metabase_after_writes", side_effect=SyncTimeoutError("t")),
            pytest.raises(SyncTimeoutError),
        ):
            run(runner, method, source(5))
        self._assert_after_failure(runner, method)

    def test_error_inside_dlt_load_after_the_commit(self, tmp_path: Any, method: str) -> None:
        runner = seeded(tmp_path, method)
        with (
            patch.object(dlt.Pipeline, "_update_last_run_context", side_effect=OSError("full")),
            pytest.raises(Exception, match="full"),
        ):
            run(runner, method, source(5))
        self._assert_after_failure(runner, method)

    def test_first_ever_sync(self, tmp_path: Any, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        with post_load_error(), pytest.raises(RuntimeError, match="post"):
            run(runner, method, source(5))
        if method == "dlt":
            self._assert_rows_arrive_once(runner, method)
            return
        take_stop(runner, NAME)
        assert run(runner, method, source(6))["status"] == "success"
        assert events(runner) == sorted([*upto(5), *upto(6)])

    def test_two_packages_in_one_run(self, tmp_path: Any, method: str) -> None:
        """A renamed source puts the state in a second package; loading prunes the first one."""
        runner = DltPipelineRunner(tmp_path)
        assert run(runner, method, source(3, name="before"))["status"] == "success"
        with (
            patch(f"{LIFECYCLE}.stop_metabase_for_writes", return_value=True),
            patch(f"{LIFECYCLE}.start_metabase_after_writes", side_effect=RuntimeError("post")),
            pytest.raises(RuntimeError, match="post"),
        ):
            run(runner, method, source(5, name="renamed"))
        assert cursor(schema="renamed") == (5 if method == "dlt" else None)

    def test_replace_table_next_to_the_append_table(self, tmp_path: Any, method: str) -> None:
        runner = seeded(tmp_path, method, snap="replace")
        with post_load_error(), pytest.raises(RuntimeError, match="post"):
            run(runner, method, source(5, snap="replace"))
        self._assert_after_failure(runner, method, snap="replace")

    def test_replace_table_with_a_cursor_next_to_the_append_table(
        self, tmp_path: Any, method: str
    ) -> None:
        """dlt clears this resource's cursor before the next extract, so keeping it is harmless."""
        runner = seeded(tmp_path, method, snap="window")
        with post_load_error(), pytest.raises(RuntimeError, match="post"):
            run(runner, method, source(5, snap="window"))
        self._assert_after_failure(runner, method, snap="window")
        assert events(runner, "snap") == upto(6)

    def test_row_count_unreadable_makes_the_empty_check_fail(
        self, tmp_path: Any, method: str
    ) -> None:
        """The post-load empty check reports a failure; the committed rows must not load again."""
        runner = seeded(tmp_path, method, snap="replace")
        real = runner_module._connect_with_lock_retry

        def connect(path: Any, name: str, operation: str, **kwargs: Any) -> Any:
            if operation == "load-stats-query":
                raise duckdb.IOException("could not set lock")
            return real(path, name, operation, **kwargs)

        with patch.object(runner_module, "_connect_with_lock_retry", connect):
            result = run(runner, method, source(5, snap="replace"))
        assert result["status"] == "failed"
        self._assert_after_failure(runner, method, snap="replace")

    def test_empty_table_found_after_the_load(self, tmp_path: Any, method: str) -> None:
        """Same for the per-table check (here the replace table is emptied behind the sync)."""
        runner = seeded(tmp_path, method, snap="replace")
        real = DltPipelineRunner._load_with_lock

        def load_then_empty(self: Any, *args: Any, **kwargs: Any) -> Any:
            info = real(self, *args, **kwargs)
            execute(self, f'DELETE FROM "raw_{NAME}"."snap"')
            return info

        with patch.object(DltPipelineRunner, "_load_with_lock", load_then_empty):
            result = run(runner, method, source(5, snap="replace"))
        assert result["status"] == "failed"
        self._assert_after_failure(runner, method, snap="replace")

    def test_interrupt_after_the_load(self, tmp_path: Any, method: str) -> None:
        runner = seeded(tmp_path, method)
        with patch.object(DltPipelineRunner, "_extract_load_stats", side_effect=KeyboardInterrupt):
            assert run(runner, method, source(5))["status"] == "interrupted"
        self._assert_rows_arrive_once(runner, method)


@pytest.mark.parametrize("method", METHODS)
class TestNotProvablyCommittedStillRestores:
    def test_one_job_fails_terminally_while_another_commits(
        self, tmp_path: Any, method: str
    ) -> None:
        """Keeping the new state would skip the failed table's rows for good.

        dlt aborted the package after the events rows committed, so plain syncs are stopped
        (B05, test_aborted_partial_load.py); deleting the stop, the way on it names without a full
        refresh, reads the failed rows again.
        """
        runner = seeded(tmp_path, method, extra=("other",))
        execute(runner, f'CREATE UNIQUE INDEX ux ON "raw_{NAME}"."other"(u)')
        with pytest.raises(Exception, match="failed terminally"):
            run(runner, method, source(5, extra=("other",)))
        assert (cursor(), cursor("other")) == (3, 3)

        execute(runner, f"DROP INDEX raw_{NAME}.ux")
        stopped = run(runner, method, source(5, extra=("other",)))
        assert stopped["error_type"] == ABORTED_LOAD_ERROR_TYPE
        (runner._pipeline_dir(NAME) / MARKER).unlink()
        assert run(runner, method, source(5, extra=("other",)))["status"] == "success"
        assert events(runner, "other") == upto(5)

    def test_failed_jobs_allowed_by_config_then_a_later_error(
        self, tmp_path: Any, method: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = seeded(tmp_path, method, extra=("other",))
        execute(runner, f'CREATE UNIQUE INDEX ux ON "raw_{NAME}"."other"(u)')
        monkeypatch.setenv("LOAD__RAISE_ON_FAILED_JOBS", "false")
        with post_load_error(), pytest.raises(RuntimeError, match="post"):
            run(runner, method, source(5, extra=("other",)))
        assert (cursor(), cursor("other")) == (3, 3)

    def test_package_cannot_be_read(self, tmp_path: Any, method: str) -> None:
        """The package cannot be read when the committed check asks, after the load.

        Before the load it can (an unreadable package then refuses the load before anything is
        written: test_waiting_packages_guard.py).
        """
        runner = seeded(tmp_path, method)
        real_info = dlt.Pipeline.get_load_package_info
        loaded: list[bool] = []

        def disk_full(self: Any, *args: Any, **kwargs: Any) -> Any:
            loaded.append(True)
            raise OSError("full")

        def info(self: Any, load_id: str) -> Any:
            if loaded:
                raise OSError("unreadable")
            return real_info(self, load_id)

        with (
            patch.object(dlt.Pipeline, "_update_last_run_context", disk_full),
            patch.object(dlt.Pipeline, "get_load_package_info", info),
            pytest.raises(Exception, match="full"),
        ):
            run(runner, method, source(5))
        assert cursor() == 3

    def test_job_error_that_leaves_the_package_pending_is_unchanged(
        self, tmp_path: Any, method: str
    ) -> None:
        runner = seeded(tmp_path, method, extra=("other",))
        real = InsertValuesLoadJob.run

        def busy(self: Any) -> Any:
            if self._load_table["name"] == "other":
                raise DatabaseTransientException(Exception("busy"))
            return real(self)

        with patch.object(InsertValuesLoadJob, "run", busy), pytest.raises(Exception, match="busy"):
            run(runner, method, source(5, extra=("other",)))
        assert run(runner, method, source(5, extra=("other",)))["status"] == "success"
        assert events(runner) == events(runner, "other") == upto(5)

    def test_dict_form_replace_with_a_cursor(self, tmp_path: Any, method: str) -> None:
        """dlt keeps this resource's cursor between runs, so the rows are read again as before."""
        disposition = {"disposition": "replace"}
        runner = seeded(tmp_path, method, snap=disposition)
        with post_load_error(), pytest.raises(RuntimeError, match="post"):
            run(runner, method, source(5, snap=disposition))
        assert cursor("snap") == 3

        take_stop(runner, NAME)  # `events` holds committed rows a re-read adds again
        assert run(runner, method, source(6, snap=disposition))["status"] == "success"
        assert events(runner, "snap") == [4, 5, 6]


@pytest.mark.parametrize("pending", [None, frozenset()], ids=["dlt cannot say", "no new package"])
def test_not_committed_without_a_package_to_show(pending: Any) -> None:
    run_load = RunLoad(source(1), frozenset(), None, shipped=True)
    run_load.normalized(pending)
    assert run_load.committed(object()) is False


def test_one_unreadable_answer_outweighs_a_committed_package() -> None:
    """The retry path normalizes twice: if dlt could not say once, nothing is claimed."""
    run_load = RunLoad(source(1), frozenset(), None, shipped=True)
    run_load.normalized(frozenset({"1"}))
    run_load.normalized(None)
    run_load.loaded(SimpleNamespace(load_packages=[_package("1")]))
    assert run_load.committed(dlt.pipeline(pipeline_name=NAME)) is False


def _package(load_id: str) -> Any:
    return SimpleNamespace(load_id=load_id, state="loaded", jobs={})


def fed_by_a_cursor(count: int, exposed: bool) -> Any:
    """A replace table `detail` fed by an incremental parent (returned by the source or not)."""

    @dlt.resource(name="events", write_disposition="append")
    def parent(updated_at: Any = dlt.sources.incremental("updated_at", initial_value=0)) -> Any:
        for i in range(1, count + 1):
            yield {"id": i, "updated_at": i}

    @dlt.transformer(name="detail", write_disposition="replace")
    def detail(item: Any) -> Any:
        yield item

    @dlt.source(name=NAME)
    def _src() -> Any:
        events_resource = parent()
        child = events_resource | detail()
        return [events_resource, child] if exposed else [child]

    return _src()


@pytest.mark.parametrize("exposed", [True, False], ids=["parent returned", "parent hidden"])
def test_replace_table_fed_by_an_incremental_parent(tmp_path: Any, exposed: bool) -> None:
    """dlt keeps the parent's cursor, so the rows are read again as before."""
    runner = DltPipelineRunner(tmp_path)
    assert run(runner, "dlt", fed_by_a_cursor(3, exposed))["status"] == "success"
    with post_load_error(), pytest.raises(RuntimeError, match="post"):
        run(runner, "dlt", fed_by_a_cursor(5, exposed))
    assert cursor() == 3

    if exposed:  # the append parent's committed rows would be read again
        take_stop(runner, NAME)
    assert run(runner, "dlt", fed_by_a_cursor(6, exposed))["status"] == "success"
    assert events(runner, "detail") == [4, 5, 6]


def test_retry_without_the_failing_resource_then_a_later_error(tmp_path: Any) -> None:
    runner = seeded(tmp_path, "dlt", extra=("other",))
    with (
        post_load_error(),
        patch.object(runner_module.time, "sleep"),
        pytest.raises(Exception, match="resource other"),
    ):
        run(runner, "dlt", source(5, extra=("other",), broken="other"))
    assert (cursor(), cursor("other")) == (5, 3)

    assert run(runner, "dlt", source(5, extra=("other",)))["status"] == "success"
    assert events(runner) == events(runner, "other") == upto(5)


def test_error_message_says_the_data_was_loaded(
    tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = DltPipelineRunner(tmp_path)
    config = DataSource(name=NAME, type=SourceType.CHESS)
    with (
        patch(
            "dango.ingestion.dlt_runner.get_source_metadata",
            return_value={"dlt_package": "fixture", "dlt_function": "fixture_func"},
        ),
        patch.object(runner, "_check_dependencies", return_value=(True, [])),
        patch.object(runner, "_build_source_config", return_value={}),
        patch.object(runner, "_load_dlt_source", return_value=source(5)),
        patch.object(runner, "_check_oauth_token_expiry", return_value=None),
        patch.object(runner, "_inject_oauth_credentials", side_effect=lambda t, k: k),
        patch(f"{LIFECYCLE}.stop_metabase_for_writes", return_value=True),
        patch(f"{LIFECYCLE}.start_metabase_after_writes", side_effect=RuntimeError("t")),
    ):
        result = runner.run_source(config)
    assert result["status"] == "failed"
    out = " ".join(capsys.readouterr().out.split())
    assert "Keeping pipeline state: the data was already loaded" in out
    assert "Restoring" not in out
