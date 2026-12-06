"""tests/unit/test_full_refresh_narrowed_pending.py

A `--full-refresh` that does not reload a resource must not discard that resource's rows still waiting from an earlier failed run. Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, ids, snapshot, sync

pytestmark = pytest.mark.unit

NAME = "fr"
REFUSAL = "was not fully refreshed"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def source(count: int, *, a: str = "append", b: str = "append", only: str = "") -> Any:
    """Tables `a` and `b` (with a child table) holding ids 1..count; `only` narrows to one.

    Append and merge resources read past an incremental cursor, replace resources read everything.
    """

    def make(name: str, disposition: str) -> Any:
        hints: dict[str, Any] = {"primary_key": "id"} if disposition == "merge" else {}

        def rows() -> Any:
            return [{"id": i, "kids": [i]} for i in range(1, count + 1)]

        if disposition == "replace":

            @dlt.resource(name=name, write_disposition=disposition)
            def whole() -> Any:
                yield from rows()

            return whole

        @dlt.resource(name=name, write_disposition=disposition, **hints)
        def newer(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
            yield from rows()

        return newer

    resources = [make("a", a), make("b", b)]

    @dlt.source(name=NAME)
    def _src() -> Any:
        return resources

    src = _src()
    return src.with_resources(only) if only else src


def failed_run(runner: DltPipelineRunner, method: str, src: Any, step: str = "load") -> None:
    """A sync that fails at `step` and leaves its package waiting (extracted or normalized)."""
    target = (
        patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("broke"))
        if step == "load"
        else patch.object(dlt.Pipeline, "normalize", side_effect=RuntimeError("broke"))
    )
    with target, pytest.raises(RuntimeError, match="broke"):
        sync(runner, method, NAME, src)
    assert dlt.attach(NAME).has_pending_data


def cursors(resource_names: tuple[str, ...] = ("a", "b")) -> dict[str, Any]:
    state = dlt.attach(NAME).state["sources"][NAME]["resources"]
    return {
        n: state.get(n, {}).get("incremental", {}).get("id", {}).get("last_value")
        for n in resource_names
    }


# `a` decides the path: append / merge reload through the staging schema, replace drops the state
SHAPES = [("append", "append"), ("merge", "merge"), ("replace", "append")]


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("a,b", SHAPES, ids=["append", "merge", "replace-path"])
@pytest.mark.parametrize("step", ["load", "normalize"])
def test_a_narrowed_refresh_does_not_discard_waiting_rows_of_another_resource(
    tmp_path: Any, method: str, a: str, b: str, step: str
) -> None:
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, source(3, a=a, b=b))["status"] == "success"
    failed_run(runner, method, source(5, a=a, b=b), step)
    before, position = snapshot(runner, NAME), cursors(("b",))

    refused = sync(runner, method, NAME, source(5, a=a, b=b, only="a"), full_refresh=True)

    assert refused["status"] == "failed"
    assert REFUSAL in refused["error"] and "for b," in refused["error"]
    assert "pipeline_name" not in refused["error"]
    assert f"dango sync {NAME}" in refused["error"]
    assert snapshot(runner, NAME) == before
    assert cursors(("b",)) == position
    assert dlt.attach(NAME).has_pending_data

    # The way out the message names: a plain sync loads the waiting rows, then the refresh runs
    assert sync(runner, method, NAME, source(5, a=a, b=b, only="a"))["status"] == "success"
    assert ids(runner, NAME, "b") == [1, 2, 3, 4, 5]
    assert len(snapshot(runner, NAME)["b__kids"]) == 5  # the nested table too
    again = sync(runner, method, NAME, source(5, a=a, b=b, only="a"), full_refresh=True)
    assert again["status"] == "success", again.get("error")
    assert ids(runner, NAME, "a") == [1, 2, 3, 4, 5]
    assert ids(runner, NAME, "b") == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("a,b", SHAPES, ids=["append", "merge", "replace-path"])
class TestTheRefreshStillRuns:
    def test_when_it_reloads_everything_that_is_waiting(
        self, tmp_path: Any, method: str, a: str, b: str
    ) -> None:
        """Selecting the waiting resource again is the other way out."""
        runner = DltPipelineRunner(tmp_path)
        assert sync(runner, method, NAME, source(3, a=a, b=b))["status"] == "success"
        failed_run(runner, method, source(5, a=a, b=b))

        refreshed = sync(runner, method, NAME, source(5, a=a, b=b), full_refresh=True)

        assert refreshed["status"] == "success", refreshed.get("error")
        assert ids(runner, NAME, "a") == [1, 2, 3, 4, 5]
        assert ids(runner, NAME, "b") == [1, 2, 3, 4, 5]
        assert not dlt.attach(NAME).has_pending_data

    def test_when_only_the_refreshed_resource_is_waiting(
        self, tmp_path: Any, method: str, a: str, b: str
    ) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert sync(runner, method, NAME, source(3, a=a, b=b))["status"] == "success"
        failed_run(runner, method, source(5, a=a, b=b, only="a"))

        refreshed = sync(runner, method, NAME, source(5, a=a, b=b, only="a"), full_refresh=True)

        assert refreshed["status"] == "success", refreshed.get("error")
        assert ids(runner, NAME, "a") == [1, 2, 3, 4, 5]
        assert ids(runner, NAME, "b") == [1, 2, 3]

    def test_when_nothing_is_waiting(self, tmp_path: Any, method: str, a: str, b: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert sync(runner, method, NAME, source(3, a=a, b=b))["status"] == "success"

        refreshed = sync(runner, method, NAME, source(5, a=a, b=b, only="a"), full_refresh=True)

        assert refreshed["status"] == "success", refreshed.get("error")
        assert ids(runner, NAME, "a") == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("method", METHODS)
def test_a_waiting_package_that_cannot_be_read_does_not_block_the_refresh(
    tmp_path: Any, method: str
) -> None:
    """A full refresh is how a broken pipeline folder is repaired: only what is read can refuse."""
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, source(3))["status"] == "success"
    failed_run(runner, method, source(5))
    package = next((tmp_path / "dlt_data" / "pipelines" / NAME / "load" / "normalized").iterdir())
    (package / "schema.json").write_text("not json", encoding="utf-8")

    refreshed = sync(runner, method, NAME, source(5, only="a"), full_refresh=True)

    assert refreshed["status"] == "success", refreshed.get("error")


def test_rows_of_another_source_on_the_same_pipeline_name_name_that_source(tmp_path: Any) -> None:
    """A sync of this source would load them into its own schema, so the message says which to run."""
    runner = DltPipelineRunner(tmp_path)
    shared = {"pipeline_name": "shared"}

    def other(count: int) -> Any:
        @dlt.resource(name="theirs", write_disposition="append")
        def theirs() -> Any:
            yield from [{"id": i} for i in range(1, count + 1)]

        @dlt.source(name="other_source")
        def _src() -> Any:
            return theirs

        return _src()

    assert sync(runner, "native", NAME, source(3), native=shared)["status"] == "success"
    assert sync(runner, "native", "second", other(3), native=shared)["status"] == "success"
    with (
        patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("broke")),
        pytest.raises(RuntimeError, match="broke"),
    ):
        sync(runner, "native", "second", other(5), native=shared)

    refused = sync(runner, "native", NAME, source(5), native=shared, full_refresh=True)

    assert refused["status"] == "failed" and "for theirs," in refused["error"]
    assert "extracted by the dlt source other_source" in refused["error"]
    assert sync(runner, "native", "second", other(5), native=shared)["status"] == "success"
    again = sync(runner, "native", NAME, source(5), native=shared, full_refresh=True)
    assert again["status"] == "success", again.get("error")


def shop(dlt_name: str, count: int) -> Any:
    """An append `orders` and a replace `refunds` in a dlt source called `dlt_name`."""

    @dlt.resource(name="orders", write_disposition="append")
    def orders(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from [{"id": i} for i in range(1, count + 1)]

    @dlt.resource(name="refunds", write_disposition="replace")
    def refunds() -> Any:
        yield from [{"id": i} for i in range(1, count + 1)]

    @dlt.source(name=dlt_name)
    def _src() -> Any:
        return [orders, refunds]

    return _src()


def test_rows_of_another_source_with_the_same_resource_names_are_not_discarded(
    tmp_path: Any,
) -> None:
    """Two copies of one connector on one pipeline_name: its `orders` are not this source's."""
    runner = DltPipelineRunner(tmp_path)
    shared = {"pipeline_name": "shared"}
    assert sync(runner, "native", "first", shop("shop_a", 3), native=shared)["status"] == "success"
    assert sync(runner, "native", "second", shop("shop_b", 3), native=shared)["status"] == "success"
    with (
        patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("broke")),
        pytest.raises(RuntimeError, match="broke"),
    ):
        sync(runner, "native", "second", shop("shop_b", 5), native=shared)

    refused = sync(runner, "native", "first", shop("shop_a", 5), native=shared, full_refresh=True)

    assert refused["status"] == "failed" and REFUSAL in refused["error"]
    assert "for orders, refunds," in refused["error"]
    assert "extracted by the dlt source shop_b" in refused["error"]
    assert "sync that source instead" in refused["error"]
    assert "A full refresh that includes" not in refused["error"]  # it would not load them
    assert dlt.attach("shared").has_pending_data
    assert sync(runner, "native", "second", shop("shop_b", 5), native=shared)["status"] == "success"
    assert ids(runner, "second", "orders") == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("method", METHODS)
def test_a_plain_sync_is_never_refused(tmp_path: Any, method: str) -> None:
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, source(3))["status"] == "success"
    failed_run(runner, method, source(5))

    assert sync(runner, method, NAME, source(5, only="a"))["status"] == "success"
    assert ids(runner, NAME, "b") == [1, 2, 3, 4, 5]
