"""tests/unit/test_full_refresh_bare_resource.py

N6: a source whose function returns a bare `DltResource` (not a `DltSource`). dlt keys such a
resource's saved state by the pipeline's schema, named after the pipeline, so the staged
`--full-refresh` (pipeline `<name>_fullrefresh_staging`) saves its cursor under another key than the
real pipeline. The real pipeline must still adopt it: otherwise the next plain sync resumes from the
pre-refresh cursor and appends the refreshed rows a second time. Real dlt pipelines against a local
DuckDB, both sync methods.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.refresh_state import staged_source_state
from tests.factories.empty_guard_runs import METHODS, sync
from tests.factories.refresh_cursor_runs import NAME, events, source, table_ids

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def run(runner: DltPipelineRunner, method: str, src: Any, **kwargs: Any) -> dict[str, Any]:
    result = sync(runner, method, NAME, src, **kwargs)
    assert result["status"] == "success", result.get("error")
    return result


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def saved_sources(pipeline: str = NAME) -> dict[str, Any]:
    path = Path(os.environ["DLT_DATA_DIR"]) / "pipelines" / pipeline / "state.json"
    return json.loads(path.read_text(encoding="utf-8")).get("sources", {})


def cursor(sources: dict[str, Any], key: str, resource: str = "events") -> Any:
    state = sources[key]["resources"][resource]["incremental"]["updated_at"]
    return state["last_value"]


@pytest.mark.parametrize("method", METHODS)
class TestBareResource:
    def test_next_plain_sync_after_a_refresh_loads_only_newer_rows(
        self, tmp_path: Any, method: str
    ) -> None:
        runner = DltPipelineRunner(tmp_path)
        run(runner, method, events(4))
        run(runner, method, events(5), full_refresh=True)
        assert table_ids(runner, "events") == upto(5)
        assert cursor(saved_sources(), NAME) == 5

        run(runner, method, events(6))
        assert table_ids(runner, "events") == upto(6)

    def test_the_refresh_leaves_no_state_under_the_staging_name(
        self, tmp_path: Any, method: str
    ) -> None:
        runner = DltPipelineRunner(tmp_path)
        run(runner, method, events(4))
        run(runner, method, events(5), full_refresh=True)
        assert set(saved_sources()) == {NAME}

    def test_merge_without_key(self, tmp_path: Any, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        run(runner, method, events(4, disposition="merge"))
        run(runner, method, events(5, disposition="merge"), full_refresh=True)
        run(runner, method, events(6, disposition="merge"))
        assert table_ids(runner, "events") == upto(6)

    def test_a_first_ever_refresh(self, tmp_path: Any, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        run(runner, method, events(5), full_refresh=True)
        assert cursor(saved_sources(), NAME) == 5
        run(runner, method, events(6))
        assert table_ids(runner, "events") == upto(6)

    def test_a_refresh_after_a_failed_load(self, tmp_path: Any, method: str) -> None:
        """The failed load leaves a package with a newer state waiting; the refresh drops it, and the
        next plain sync neither loads it nor moves its position back up to it."""
        runner = DltPipelineRunner(tmp_path)
        run(runner, method, events(4))
        with (
            patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("lf")),
            pytest.raises(RuntimeError, match="lf"),
        ):
            sync(runner, method, NAME, events(6))
        run(runner, method, events(7), full_refresh=True)
        assert cursor(saved_sources(), NAME) == 7
        run(runner, method, events(8))
        assert table_ids(runner, "events") == upto(8)

    def test_two_refreshes_in_a_row(self, tmp_path: Any, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        run(runner, method, events(4))
        run(runner, method, events(5), full_refresh=True)
        run(runner, method, events(7), full_refresh=True)
        assert cursor(saved_sources(), NAME) == 7
        run(runner, method, events(8))
        assert table_ids(runner, "events") == upto(8)


@pytest.mark.parametrize("first", [True, False], ids=["first-ever-refresh", "after-a-sync"])
def test_dlt_native_pipeline_name_ending_in_pipeline(tmp_path: Any, first: bool) -> None:
    """dlt names the schema after the pipeline without a `_pipeline` suffix: `ev_pipeline` keys
    its state under `ev`, its staging pipeline under `ev_pipeline_fullrefresh_staging`. Before any
    sync the real pipeline has no default schema yet, so the name is worked out the same way."""
    runner = DltPipelineRunner(tmp_path)
    native = {"pipeline_name": "ev_pipeline"}
    if not first:
        run(runner, "native", events(4), native=native)
    run(runner, "native", events(5), native=native, full_refresh=True)
    sources = saved_sources("ev_pipeline")
    assert set(sources) == {"ev"}
    assert cursor(sources, "ev") == 5
    run(runner, "native", events(6), native=native)
    assert table_ids(runner, "events") == upto(6)


@pytest.mark.parametrize("method", METHODS)
def test_a_source_keeps_its_own_key(tmp_path: Any, method: str) -> None:
    """Control: a DltSource is keyed by its own name in both pipelines."""
    runner = DltPipelineRunner(tmp_path)
    run(runner, method, source(events(4)))
    run(runner, method, source(events(5)), full_refresh=True)
    assert set(saved_sources()) == {NAME}
    assert cursor(saved_sources(), NAME) == 5
    run(runner, method, source(events(6)))
    assert table_ids(runner, "events") == upto(6)


@pytest.mark.parametrize("method", METHODS)
def test_a_pipeline_whose_default_schema_came_from_a_source(tmp_path: Any, method: str) -> None:
    """The function returned a `dlt.source` named `other` first, then a bare resource: dlt keeps
    putting the resource in the real pipeline's default schema `other`, so the cursor goes there."""
    runner = DltPipelineRunner(tmp_path)

    @dlt.source(name="other")
    def other() -> Any:
        yield events(3)

    run(runner, method, other())
    run(runner, method, events(4))
    assert cursor(saved_sources(), "other") == 4
    run(runner, method, events(5), full_refresh=True)
    assert set(saved_sources()) == {"other"}
    assert cursor(saved_sources(), "other") == 5
    run(runner, method, events(6))
    assert table_ids(runner, "events") == upto(6)


def pipe(name: str, default_schema: str | None = None, sources: Any = None) -> Any:
    return SimpleNamespace(
        pipeline_name=name, default_schema_name=default_schema, state={"sources": sources or {}}
    )


def res(value: int) -> dict[str, Any]:
    return {"resources": {"events": {"incremental": {"updated_at": {"last_value": value}}}}}


class TestStagedKeys:
    """Only the key dlt named after the staging pipeline moves; every other key stays as it is."""

    def test_a_source_keyed_by_its_own_name_stays_whatever_the_real_default(self) -> None:
        staging = pipe("ev_fullrefresh_staging", "ev", {"ev": res(5)})
        assert staged_source_state(staging, pipe("ev", "other")) == {"ev": res(5)}

    def test_other_schemas_stay_and_the_bare_key_moves(self) -> None:
        staging = pipe(
            "ev_fullrefresh_staging", None, {"ev_fullrefresh_staging": res(5), "x": res(1)}
        )
        assert staged_source_state(staging, pipe("ev", None)) == {"ev": res(5), "x": res(1)}

    def test_a_key_already_there_is_merged_not_replaced(self) -> None:
        staged = {
            "ev_fullrefresh_staging": res(5),
            "ev": {"resources": {"dims": {"k": 1}}, "own": 2},
        }
        got = staged_source_state(pipe("ev_fullrefresh_staging", None, staged), pipe("ev"))
        assert got == {"ev": {"resources": {"dims": {"k": 1}, **res(5)["resources"]}, "own": 2}}

    def test_without_the_real_pipeline_nothing_moves(self) -> None:
        staging = pipe("ev_fullrefresh_staging", None, {"ev_fullrefresh_staging": res(5)})
        assert staged_source_state(staging) == {"ev_fullrefresh_staging": res(5)}

    def test_the_copy_is_not_the_staging_pipelines_state(self) -> None:
        staging = pipe("ev_fullrefresh_staging", None, {"ev_fullrefresh_staging": res(5)})
        got = staged_source_state(staging, pipe("ev"))
        got["ev"]["resources"]["events"]["incremental"]["updated_at"]["last_value"] = 9
        assert staging.state["sources"] == {"ev_fullrefresh_staging": res(5)}
