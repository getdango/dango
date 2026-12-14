"""tests/unit/test_aborted_load_after_commit.py

N7: a sync whose load committed and that then failed in a later step (the Metabase restart, the
checks after the load) puts the position from before the sync back whenever keeping the new one is
not known to be safe (`dlt_native` and `rest_api` sources, and a built-in connector with a replace
table whose position may carry over). A plain sync would then read the committed rows again and
store them twice in tables that add rows. The put-back now leaves the same stop on plain syncs as
an aborted load (`aborted_load.py`), written before the state is touched, so the next plain sync is
refused until `--full-refresh`. Real dlt, real DuckDB.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.config.models import DataSource, SourceType
from dango.ingestion import aborted_load
from dango.ingestion.aborted_load import (
    ABORTED_LOAD_ERROR_TYPE,
    MARKER,
    AbortedLoad,
    CommittedWrites,
)
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.connector_contract import FakeHttp
from tests.factories.empty_guard_runs import ids, sync

pytestmark = pytest.mark.unit

NAME = "ev"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def _source(count: int, shape: str) -> Any:
    """`events` (append, incremental) and, unless *shape* is "append", a replace table `lookup`.

    "position beside" changes `dlt.current.source_state()` each run (zendesk and pipedrive do on a
    first sync), so even a built-in connector cannot keep the new position.
    """

    @dlt.resource(name="events", write_disposition="append")
    def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, count + 1))

    @dlt.resource(name="lookup", write_disposition="replace")
    def lookup() -> Any:
        if shape == "position beside":
            dlt.current.source_state()["definitions"] = count
        yield {"id": 1}

    @dlt.source(name=NAME)
    def src() -> Any:
        return [events] if shape == "append" else [events, lookup]

    return src()


def _rest_api_run(runner: DltPipelineRunner, count: int, **kwargs: Any) -> dict[str, Any]:
    def events(request: Any) -> Any:
        since = int(request.url.split("since=")[1].split("&")[0])
        return [{"id": i} for i in range(since + 1, count + 1)]

    incremental = {"cursor_path": "id", "start_param": "since", "initial_value": 0}
    appended = {"path": "events", "paginator": "single_page", "incremental": incremental}
    settings = {
        "base_url": "https://api.invalid/",
        "endpoints": [
            {"name": "events", "endpoint": appended, "write_disposition": "append"},
            {
                "name": "lookup",
                "endpoint": {"path": "lookup", "paginator": "single_page"},
                "write_disposition": "replace",
            },
        ],
    }
    http = FakeHttp().route(r"api\.invalid/events", events)
    with (
        http.route(r"api\.invalid/lookup", lambda _request: [{"id": 1}]).active(),
        patch.object(runner, "_build_source_config", return_value=settings),
        patch.object(runner, "_check_oauth_token_expiry", return_value=None),
    ):
        return runner._run_dlt_source(DataSource(name=NAME, type=SourceType.REST_API), **kwargs)


#: (sync method, source shape): every way a committed load is followed by a put-back
KINDS = {
    "dlt_native, append only": ("native", "append"),
    "dlt_native, append beside replace": ("native", "replace"),
    "rest_api, append beside replace": ("rest_api", "replace"),
    "built-in, position beside a replace table": ("dlt", "position beside"),
}


def _runner_for(kind: str, tmp_path: Path) -> tuple[DltPipelineRunner, Callable[..., Any]]:
    method, shape = KINDS[kind]
    runner = DltPipelineRunner(tmp_path)

    def run(count: int, **kwargs: Any) -> dict[str, Any]:
        if method == "rest_api":
            return _rest_api_run(runner, count, **kwargs)
        return sync(runner, method, NAME, _source(count, shape), **kwargs)

    return runner, run


def _stats_fail() -> AbstractContextManager[Any]:
    return patch.object(DltPipelineRunner, "_extract_load_stats", side_effect=RuntimeError("post"))


@contextmanager
def _metabase_restart_fails() -> Iterator[None]:
    def start(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("post")

    with patch.multiple(
        "dango.platform.common.metabase_lifecycle",
        stop_metabase_for_writes=lambda *_a, **_k: True,
        start_metabase_after_writes=start,
    ):
        yield


FAILURES = {"stats after the load": _stats_fail, "metabase restart": _metabase_restart_fails}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("kind", KINDS)
def test_a_put_back_after_a_committed_load_stops_plain_syncs(
    tmp_path: Path, kind: str, failure: str
) -> None:
    runner, run = _runner_for(kind, tmp_path)
    assert run(3)["status"] == "success"
    with FAILURES[failure](), pytest.raises(RuntimeError, match="post"):
        run(5)
    folder = runner._pipeline_dir(NAME)
    assert (folder / MARKER).is_file()

    refused = run(6)
    assert refused["status"] == "failed"
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    text = " ".join(refused["error"].split())
    assert "failed after its load was written to the warehouse" in text
    assert "events" in text and f"dango sync {NAME} --full-refresh" in text
    assert str(folder / MARKER) in text
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 5]  # refused: nothing stored twice

    # the recovery the refusal names: no row is missing and none is stored twice
    assert run(6, full_refresh=True)["status"] == "success"
    assert not (folder / MARKER).exists()
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 5, 6]
    assert run(7)["status"] == "success"
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 5, 6, 7]


def test_deleting_the_stop_costs_what_it_says(tmp_path: Path) -> None:
    """The way on without a refresh: plain syncs run again and the named load is stored twice."""
    runner, run = _runner_for("dlt_native, append only", tmp_path)
    assert run(3)["status"] == "success"
    with _stats_fail(), pytest.raises(RuntimeError, match="post"):
        run(5)
    refused = run(6)
    text = " ".join(refused["error"].split())
    assert "table events then holds the rows of load" in text and "(no row is missing)" in text
    (runner._pipeline_dir(NAME) / MARKER).unlink()

    assert run(6)["status"] == "success"
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 4, 5, 5, 6]


def _merge_and_replace(count: int) -> Any:
    @dlt.resource(name="events", write_disposition="merge", primary_key="id")
    def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, count + 1))

    @dlt.resource(name="lookup", write_disposition="replace")
    def lookup() -> Any:
        yield {"id": 1}

    @dlt.source(name=NAME)
    def src() -> Any:
        return [events, lookup]

    return src()


@pytest.mark.parametrize("kind", ["merge with a key, replace", "built-in, append"])
def test_no_stop_when_the_next_plain_sync_is_exact(tmp_path: Path, kind: str) -> None:
    """Reading rows again into merge-with-key and replace tables rewrites them; a built-in
    connector keeps the new position (WP-97). Neither stops plain syncs."""
    runner = DltPipelineRunner(tmp_path)
    if kind == "built-in, append":

        def run(count: int) -> dict[str, Any]:
            return sync(runner, "dlt", NAME, _source(count, "append"))
    else:

        def run(count: int) -> dict[str, Any]:
            return sync(runner, "native", NAME, _merge_and_replace(count))

    assert run(3)["status"] == "success"
    with _stats_fail(), pytest.raises(RuntimeError, match="post"):
        run(5)
    assert not (runner._pipeline_dir(NAME) / MARKER).exists()
    assert run(6)["status"] == "success"
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 5, 6]


def test_a_failure_before_the_load_does_not_stop(tmp_path: Path) -> None:
    """Nothing of this run is in the warehouse: putting the old position back is exact."""
    runner, run = _runner_for("dlt_native, append only", tmp_path)
    assert run(3)["status"] == "success"
    fails = patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("pre"))
    with fails, pytest.raises(RuntimeError, match="pre"):
        run(5)
    assert not (runner._pipeline_dir(NAME) / MARKER).exists()
    assert run(6)["status"] == "success"
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("method", ["native", "dlt"])
def test_the_check_after_the_load_that_finds_an_emptied_table(tmp_path: Path, method: str) -> None:
    """The per-table empty-replace check after the load puts the old position back too."""
    runner = DltPipelineRunner(tmp_path)
    shape = "replace" if method == "native" else "position beside"
    assert sync(runner, method, NAME, _source(3, shape))["status"] == "success"

    real_counts = DltPipelineRunner._get_source_table_rows
    real_load = DltPipelineRunner._load_with_lock
    loaded: list[bool] = []

    def load(self: DltPipelineRunner, *args: Any, **kwargs: Any) -> Any:
        info = real_load(self, *args, **kwargs)
        loaded.append(True)
        return info

    def counts(self: DltPipelineRunner, *args: Any, **kwargs: Any) -> Any:
        found = real_counts(self, *args, **kwargs)
        return {**found, "lookup": 0} if loaded and found is not None else found

    with (
        patch.object(DltPipelineRunner, "_load_with_lock", load),
        patch.object(DltPipelineRunner, "_get_source_table_rows", counts),
    ):
        result = sync(runner, method, NAME, _source(5, shape))
    assert result["status"] == "failed" and loaded
    refused = sync(runner, method, NAME, _source(6, shape))
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 5]


def test_a_kill_during_the_put_back_leaves_the_stop(tmp_path: Path) -> None:
    """The stop is written before the state is touched: a kill in the put-back cannot remove it."""
    runner, run = _runner_for("dlt_native, append only", tmp_path)
    assert run(3)["status"] == "success"
    killed = patch.object(DltPipelineRunner, "_restore_dlt_state", side_effect=SystemExit(137))
    with _stats_fail(), killed, pytest.raises(SystemExit):
        run(5)
    refused = run(6)
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 5]


def test_a_failed_put_back_keeps_the_stop(tmp_path: Path) -> None:
    """The put-back failed part-way: either position may be saved, so the stop stays and says
    that rows may be stored twice without it."""
    runner, run = _runner_for("dlt_native, append only", tmp_path)
    assert run(3)["status"] == "success"

    def copy2(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("locked")

    real_restore = DltPipelineRunner._restore_dlt_state

    def restore(self: DltPipelineRunner, backup: Any) -> bool:
        with patch.object(shutil, "copy2", copy2):  # only the put-back fails, not the backup
            return real_restore(self, backup)

    with (
        _stats_fail(),
        patch.object(DltPipelineRunner, "_restore_dlt_state", restore),
        pytest.raises(RuntimeError, match="post"),
    ):
        run(5)
    content = aborted_load.read_marker(runner._pipeline_dir(NAME))
    assert content is not None and content["reread"] is False and content["after_commit"]
    refused = run(6)
    text = " ".join(refused["error"].split())
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert "may then be stored twice" in text


def test_a_stop_that_cannot_be_saved_is_said(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the stop the sync behaves as before (the old position goes back) and says what to do."""
    runner, run = _runner_for("dlt_native, append only", tmp_path)
    assert run(3)["status"] == "success"
    unsaved = patch.object(aborted_load, "write_marker", side_effect=OSError("disk full"))
    with _stats_fail(), unsaved, pytest.raises(RuntimeError, match="post"):
        run(5)
    out = " ".join(capsys.readouterr().out.split())
    assert "could not be saved" in out
    assert f"dango sync {NAME} --full-refresh` before the next plain sync" in out
    assert not (runner._pipeline_dir(NAME) / MARKER).exists()


def test_the_text_says_nothing_is_missing(tmp_path: Path) -> None:
    record = AbortedLoad(("1.5",), ("events",), (), True, after_commit=True)
    aborted_load.write_marker(tmp_path, record)
    text = " ".join(str(aborted_load.refusal_text("ev", tmp_path)).split())
    assert "failed after its load was written to the warehouse" in text
    assert "position from before that sync was put back" in text
    assert "failed for good" not in text and "without all of its rows" not in text
    assert "table events then holds the rows of load 1.5 twice (no row is missing)" in text

    shared = " ".join(str(aborted_load.refusal_text("ev", tmp_path, ["other"])).split())
    assert "failed after its load was written to the warehouse" in shared
    assert "source 'other' uses too" in shared


def test_a_marker_from_1_0_15_b05_reads_as_before(tmp_path: Path) -> None:
    """A stop written before this change (no ``after_commit``) keeps the aborted-load text."""
    aborted_load.write_marker(tmp_path, AbortedLoad(("1.5",), ("events",), ("items",), True))
    content = aborted_load.read_marker(tmp_path)
    assert content is not None
    content.pop("after_commit", None)
    (tmp_path / MARKER).write_text(__import__("json").dumps(content), encoding="utf-8")
    text = " ".join(str(aborted_load.refusal_text("ev", tmp_path)).split())
    assert "failed for good after part of it was written" in text


def _two_append_tables(count: int) -> Any:
    """`events` and `quiet` (append); `quiet` has rows only on the first run."""

    @dlt.resource(name="events", write_disposition="append")
    def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, count + 1))

    @dlt.resource(name="quiet", write_disposition="append")
    def quiet(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in range(1, 3))

    @dlt.source(name=NAME)
    def src() -> Any:
        return [events, quiet]

    return src()


@pytest.mark.parametrize("where", ["after the load returned", "inside dlt after the commit"])
def test_only_the_tables_this_load_wrote_are_named(tmp_path: Path, where: str) -> None:
    """dlt deletes a committed package's job files, so what it wrote is read from the load's own
    answer (returned, or carried by the error) and not guessed from the schema."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, "native", NAME, _two_append_tables(3))["status"] == "success"
    fails = (
        _stats_fail()
        if where == "after the load returned"
        else patch.object(dlt.Pipeline, "_update_last_run_context", side_effect=OSError("full"))
    )
    with fails, pytest.raises(Exception, match="post|full"):
        sync(runner, "native", NAME, _two_append_tables(5))
    content = aborted_load.read_marker(runner._pipeline_dir(NAME))
    assert content is not None and content["doubled"] == ["events"]
    assert content["missing"] == [] and content["reread"] is True and content["after_commit"]


def _package(load_id: str, state: str, jobs: dict[str, list[str]], tables: dict[str, Any]) -> Any:
    from types import SimpleNamespace

    def job(table: str) -> Any:
        return SimpleNamespace(job_file_info=SimpleNamespace(table_name=table))

    return SimpleNamespace(
        load_id=load_id,
        state=state,
        jobs={k: [job(t) for t in v] for k, v in jobs.items()},
        schema=SimpleNamespace(tables=tables),
    )


def test_what_a_run_committed_is_recorded() -> None:
    from types import SimpleNamespace

    tables = {
        "events": {"name": "events", "write_disposition": "append", "columns": {}},
        "keyed": {
            "name": "keyed",
            "write_disposition": "merge",
            "columns": {"id": {"name": "id", "data_type": "bigint", "primary_key": True}},
        },
    }
    writes = CommittedWrites()
    committed = _package("1.1", "loaded", {"completed_jobs": ["events", "keyed"]}, tables)
    writes.loaded(SimpleNamespace(load_packages=[committed]))

    class NoPackages:
        def get_load_package_info(self, load_id: str) -> Any:
            raise FileNotFoundError(load_id)

    record = writes.record(NoPackages(), frozenset({"1.1", "1.2"}))
    assert record == AbortedLoad(("1.1",), ("events",), (), True, after_commit=True)
    assert writes.record(NoPackages(), frozenset({"1.2"})) is None  # not this run's commit
    assert writes.record(NoPackages(), None) == record  # unknown ids: every commit of the run

    only_keyed = CommittedWrites()
    only_keyed.loaded(SimpleNamespace(load_packages=[_package("2.1", "loaded", {}, tables)]))
    assert only_keyed.record(NoPackages(), frozenset({"2.1"})) is None  # exact re-read

    unreadable = CommittedWrites()
    unreadable.loaded(
        SimpleNamespace(load_packages=[SimpleNamespace(load_id="3.1", state="loaded")])
    )
    found = unreadable.record(NoPackages(), frozenset({"3.1"}))
    assert found is not None and found.load_ids == ("3.1",) and found.doubled == ()


def test_an_aborted_load_and_committed_packages_make_one_record() -> None:
    aborted = AbortedLoad(("1.2",), ("log",), ("items",), True)
    committed = AbortedLoad(("1.1",), ("events",), (), True, after_commit=True)
    both = aborted_load.combine(aborted, committed)
    assert both == AbortedLoad(("1.1", "1.2"), ("events", "log"), ("items",), True, False)
    assert aborted_load.combine(None, committed) is committed
    assert aborted_load.combine(aborted, None) is aborted


def test_an_aborted_package_beside_a_committed_one_keeps_the_stop(tmp_path: Path) -> None:
    """The aborted package alone would make the put-back exact (only a keyed merge table was
    written), but another package of this run committed append rows: the stop stays and names it."""
    from types import SimpleNamespace

    import dango.ingestion.dlt_runner as runner_module

    keyed = {
        "keyed": {
            "name": "keyed",
            "write_disposition": "merge",
            "columns": {"id": {"name": "id", "data_type": "bigint", "primary_key": True}},
        }
    }
    appended = {"events": {"name": "events", "write_disposition": "append", "columns": {}}}
    runner = DltPipelineRunner(tmp_path)
    runner._run_writes = CommittedWrites()
    committed = _package("1.1", "loaded", {"completed_jobs": ["events"]}, appended)
    runner._run_writes.loaded(SimpleNamespace(load_packages=[committed]))
    aborted = _package("1.2", "aborted", {"completed_jobs": ["keyed"]}, keyed)
    folder = runner._pipeline_dir(NAME)
    folder.mkdir(parents=True)
    backup = folder.parent / f"{NAME}_backup_20261214_120000"
    backup.mkdir()

    class Pipeline:
        def get_load_package_info(self, load_id: str) -> Any:
            raise FileNotFoundError(load_id)

    with (
        patch.object(runner_module, "aborted_packages", return_value=[aborted]),
        patch.object(DltPipelineRunner, "_keep_state_for_new_package", return_value=False),
        patch.object(DltPipelineRunner, "_restore_dlt_state", return_value=True),
    ):
        runner._after_failed_run(
            Pipeline(), NAME, NAME, backup, frozenset({"1.1", "1.2"}), (None,), "restoring"
        )
    content = aborted_load.read_marker(folder)
    assert content is not None
    assert content["load_ids"] == ["1.1"] and content["doubled"] == ["events"]
    assert content["after_commit"] is True and content["missing"] == []
