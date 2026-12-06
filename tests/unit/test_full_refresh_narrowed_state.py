"""tests/unit/test_full_refresh_narrowed_state.py

A replace-only `--full-refresh` of some resources drops the pipeline's state: the saved position of a resource it does not run must stay, and every resource it does run (parents included) must start over. Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, snapshot, sync

pytestmark = pytest.mark.unit

NAME = "ns"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def rows(count: int) -> list[dict[str, int]]:
    return [{"id": i} for i in range(1, count + 1)]


def two_resources(count: int, only: str = "") -> Any:
    """`a` replaces its table and keeps a position; `b` appends past its position."""

    # the dict form keeps its state between runs, so only the full refresh starts it over
    @dlt.resource(name="a", write_disposition={"disposition": "replace"})
    def a(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from rows(count)

    @dlt.resource(name="b", write_disposition="append")
    def b(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from rows(count)

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [a, b]

    src = _src()
    return src.with_resources(only) if only else src


def parent_and_child(count: int, *, listed: bool) -> Any:
    """`child` replaces its table with one row per item of `parent`, which keeps a position.

    `listed` makes the parent a resource of the source; otherwise only the child knows it.
    """

    @dlt.resource(name="parent", write_disposition="append")
    def parent(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from rows(count)

    @dlt.transformer(data_from=parent, name="child", write_disposition="replace")
    def child(item: Any) -> Any:
        yield item

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [parent, child] if listed else [child]

    return _src().with_resources("child")


def ids_of(runner: DltPipelineRunner, table: str) -> list[int]:
    return sorted(row[0] for row in snapshot(runner, NAME)[table])


def position(resource: str) -> Any:
    state = dlt.attach(NAME).state["sources"][NAME]["resources"]
    return state.get(resource, {}).get("incremental", {}).get("id", {}).get("last_value")


@pytest.mark.parametrize("method", METHODS)
class TestANarrowedReplaceRefresh:
    def test_the_resource_left_out_keeps_its_position(self, tmp_path: Any, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert sync(runner, method, NAME, two_resources(3))["status"] == "success"

        narrowed = sync(runner, method, NAME, two_resources(5, only="a"), full_refresh=True)

        assert narrowed["status"] == "success", narrowed.get("error")
        assert ids_of(runner, "a") == [1, 2, 3, 4, 5]  # the one it runs started over
        assert position("b") == 3
        assert sync(runner, method, NAME, two_resources(5, only="b"))["status"] == "success"
        assert ids_of(runner, "b") == [1, 2, 3, 4, 5]

    def test_its_position_stays_when_the_refresh_fails_at_the_load(
        self, tmp_path: Any, method: str
    ) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert sync(runner, method, NAME, two_resources(3))["status"] == "success"

        with (
            patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("broke")),
            pytest.raises(RuntimeError, match="broke"),
        ):
            sync(runner, method, NAME, two_resources(5, only="a"), full_refresh=True)

        assert position("b") == 3
        assert sync(runner, method, NAME, two_resources(5, only="b"))["status"] == "success"
        assert ids_of(runner, "b") == [1, 2, 3, 4, 5]

    def test_the_state_backup_comes_back_when_the_kept_positions_cannot_be_written(
        self, tmp_path: Any, method: str
    ) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert sync(runner, method, NAME, two_resources(3))["status"] == "success"

        with (
            patch(
                "dango.ingestion.dlt_runner.put_back_resource_state", side_effect=OSError("full")
            ),
            pytest.raises(OSError, match="full"),
        ):
            sync(runner, method, NAME, two_resources(5, only="a"), full_refresh=True)

        assert position("b") == 3
        assert sync(runner, method, NAME, two_resources(5, only="b"))["status"] == "success"
        assert ids_of(runner, "b") == [1, 2, 3, 4, 5]

    def test_a_refresh_of_every_resource_starts_all_over(self, tmp_path: Any, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)

        @dlt.source(name=NAME)
        def _src(count: int) -> Any:
            @dlt.resource(name="a", write_disposition={"disposition": "replace"})
            def a(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
                yield from rows(count)

            return a

        assert sync(runner, method, NAME, _src(3))["status"] == "success"

        assert sync(runner, method, NAME, _src(5), full_refresh=True)["status"] == "success"

        assert ids_of(runner, "a") == [1, 2, 3, 4, 5]

    @pytest.mark.parametrize("listed", [True, False], ids=["listed", "unlisted"])
    def test_a_parent_of_a_resource_it_runs_starts_over(
        self, tmp_path: Any, method: str, listed: bool
    ) -> None:
        """Its position kept, the child's replace table would get the new items only."""
        runner = DltPipelineRunner(tmp_path)
        first = sync(runner, method, NAME, parent_and_child(3, listed=listed))
        assert first["status"] == "success", first.get("error")
        assert position("parent") == 3

        again = sync(runner, method, NAME, parent_and_child(5, listed=listed), full_refresh=True)

        assert again["status"] == "success", again.get("error")
        assert ids_of(runner, "child") == [1, 2, 3, 4, 5]
