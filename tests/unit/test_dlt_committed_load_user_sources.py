"""tests/unit/test_dlt_committed_load_user_sources.py

Sources whose tables are defined by the user (`dlt_native` code and `rest_api` settings): after a
failure past a committed load they restore the old state, as before, unless everything they load is
appended. Real dlt + DuckDB.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import duckdb
import pytest

from dango.config.models import DataSource, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.connector_contract import FakeHttp
from tests.factories.empty_guard_runs import ids, sync

pytestmark = pytest.mark.unit

NAME = "ev"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def failing_after_the_load() -> Any:
    return patch.object(DltPipelineRunner, "_extract_load_stats", side_effect=RuntimeError("post"))


def windowed(count: int, shape: str) -> Any:
    """`events` (append + incremental) and `batch`, which only yields rows past a saved position.

    `shape` says how `batch` is written and where its position is.
    """

    @dlt.resource(name="events", write_disposition="append")
    def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from [{"id": i} for i in range(1, count + 1)]

    hints: dict[str, Any] = {
        "merge key": {"write_disposition": "merge", "merge_key": "day"},
        "scd2": {"write_disposition": {"disposition": "merge", "strategy": "scd2"}},
        "replace set per item": {"write_disposition": "append"},
        "replace table variant": {"write_disposition": "append"},
    }.get(shape, {"write_disposition": "replace"})

    @dlt.resource(name="batch", **hints)
    def batch() -> Any:
        if shape == "another resource's state":
            state = dlt.current.resource_state("events")
        else:
            state = dlt.current.resource_state("position")
        rows = [{"id": i, "day": "d1"} for i in range(state.get("last", 0) + 1, count + 1)]
        if rows:
            state["last"] = count
        if shape == "replace set per item":
            yield dlt.mark.with_hints(rows, dlt.mark.make_hints(write_disposition="replace"))
        elif shape == "replace table variant":  # the resource itself stays "append"
            variant = dlt.mark.make_hints(table_name="variant", write_disposition="replace")
            yield dlt.mark.with_hints(rows, variant, create_table_variant=True)
        else:
            yield from rows

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [events, batch]

    return _src()


def current(runner: DltPipelineRunner, shape: str) -> list[int]:
    if shape != "scd2":
        return ids(runner, NAME, "variant" if shape == "replace table variant" else "batch")
    con = duckdb.connect(str(runner.duckdb_path), read_only=True)
    try:
        rows = con.execute(f'SELECT id FROM "raw_{NAME}"."batch" WHERE _dlt_valid_to IS NULL')
        return sorted(r[0] for r in rows.fetchall())
    finally:
        con.close()


@pytest.mark.parametrize(
    "shape",
    [
        "another name's state",
        "another resource's state",
        "merge key",
        "scd2",
        "replace set per item",
        "replace table variant",
    ],
)
def test_native_source_that_can_remove_rows_restores(tmp_path: Path, shape: str) -> None:
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, "native", NAME, windowed(3, shape))["status"] == "success"
    with failing_after_the_load(), pytest.raises(RuntimeError, match="post"):
        sync(runner, "native", NAME, windowed(5, shape))

    assert sync(runner, "native", NAME, windowed(7, shape))["status"] == "success"
    assert current(runner, shape) == [4, 5, 6, 7]
    assert ids(runner, NAME, "events") == [1, 2, 3, 4, 4, 5, 5, 6, 7]  # as before


@pytest.mark.parametrize("method", ["native", "registry"])
def test_only_user_defined_sources_restore_beside_a_plain_replace_table(
    tmp_path: Path, method: str
) -> None:
    def plain(count: int) -> Any:
        @dlt.resource(name="events", write_disposition="append")
        def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
            yield from [{"id": i} for i in range(1, count + 1)]

        @dlt.resource(name="lookup", write_disposition="replace")
        def lookup() -> Any:
            yield {"id": 1}

        @dlt.source(name=NAME)
        def _src() -> Any:
            return [events, lookup]

        return _src()

    run_as = "native" if method == "native" else "dlt"
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, run_as, NAME, plain(3))["status"] == "success"
    with failing_after_the_load(), pytest.raises(RuntimeError, match="post"):
        sync(runner, run_as, NAME, plain(5))
    assert sync(runner, run_as, NAME, plain(6))["status"] == "success"

    again = [4, 5] if method == "native" else []
    assert ids(runner, NAME, "events") == sorted([1, 2, 3, 4, 5, 6, *again])


@pytest.mark.parametrize("disposition", ["replace", "merge", "append"])
def test_declared_disposition_counts_without_a_table(tmp_path: Path, disposition: str) -> None:
    """A resource that has not yielded yet has no table in the schema."""

    def quiet(count: int) -> Any:
        @dlt.resource(name="events", write_disposition="append")
        def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
            yield from [{"id": i} for i in range(1, count + 1)]

        @dlt.resource(name="later", write_disposition=disposition)
        def later() -> Any:
            yield from []

        @dlt.source(name=NAME)
        def _src() -> Any:
            return [events, later]

        return _src()

    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, "native", NAME, quiet(3))["status"] == "success"
    with failing_after_the_load(), pytest.raises(RuntimeError, match="post"):
        sync(runner, "native", NAME, quiet(5))
    assert sync(runner, "native", NAME, quiet(6))["status"] == "success"

    again = [] if disposition == "append" else [4, 5]
    assert ids(runner, NAME, "events") == sorted([1, 2, 3, 4, 5, 6, *again])


@pytest.mark.parametrize("disposition", ["merge", "append"])
def test_rest_api_settings_are_user_defined(tmp_path: Path, disposition: str) -> None:
    """The endpoint's settings choose how its table is written: here a cursor and a merge key."""
    upstream = {"rows": 3}

    def events(request: Any) -> Any:
        since = int(request.url.split("since=")[1].split("&")[0])
        return [{"id": i, "day": "d1"} for i in range(since + 1, upstream["rows"] + 1)]

    endpoint: dict[str, Any] = {
        "name": "events",
        "endpoint": {
            "path": "events",
            "paginator": "single_page",
            "incremental": {"cursor_path": "id", "start_param": "since", "initial_value": 0},
        },
        "write_disposition": disposition,
        "primary_key": [],
    }
    if disposition == "merge":
        endpoint["merge_key"] = "day"
    runner = DltPipelineRunner(tmp_path)

    def run() -> dict[str, Any]:
        config = DataSource(name=NAME, type=SourceType.REST_API)
        settings = {"base_url": "https://api.invalid/", "endpoints": [dict(endpoint)]}
        with (
            patch.object(runner, "_build_source_config", return_value=settings),
            patch.object(runner, "_check_oauth_token_expiry", return_value=None),
        ):
            return runner._run_dlt_source(config)

    with FakeHttp().route(r"api\.invalid/events", events).active():
        assert run()["status"] == "success"
        upstream["rows"] = 5
        with failing_after_the_load(), pytest.raises(RuntimeError, match="post"):
            run()
        upstream["rows"] = 7
        assert run()["status"] == "success"

    # appended rows are never removed, so they keep the new position
    expected = [4, 5, 6, 7] if disposition == "merge" else [1, 2, 3, 4, 5, 6, 7]
    assert ids(runner, NAME, "events") == expected


def test_a_custom_module_cannot_stand_in_for_a_shipped_connector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry method is what marks a source as shipped, so it must import only shipped code."""
    (tmp_path / "chess.py").write_text("raise RuntimeError('user module imported')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "chess", raising=False)

    source = DltPipelineRunner(tmp_path)._load_dlt_source("chess", "source", {"players": ["x"]})

    assert "players_games" in source.resources
