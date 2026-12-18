"""tests/unit/test_full_refresh_shared_pipeline.py

Two sources in sources.yml with one dlt pipeline name share its folder: saved positions and rows
waiting to load. A `--full-refresh` of one drops that folder's waiting packages (and, for a
replace-only source, the whole folder), and Dango cannot tell whose they are, so it is refused.
Real dlt + DuckDB.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.config.models import DataSource
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.dlt_state_projects import entry, project
from tests.factories.empty_guard_runs import ids, sync

pytestmark = pytest.mark.unit

SHARED = {"pipeline_name": "shared"}


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def shop(dlt_name: str, count: int, orders: str = "append") -> Any:
    """`orders` (incremental, *orders* disposition) in a dlt source called *dlt_name*."""

    @dlt.resource(name="orders", write_disposition=orders)
    def _orders(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from [{"id": i} for i in range(1, count + 1)]

    @dlt.source(name=dlt_name)
    def _src() -> Any:
        return [_orders]

    return _src()


def failed_load(runner: DltPipelineRunner, name: str, src: Any) -> None:
    with (
        patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("broke")),
        pytest.raises(RuntimeError, match="broke"),
    ):
        sync(runner, "native", name, src, native=SHARED)


def refusal_named(result: dict[str, Any]) -> None:
    assert result["status"] == "failed"
    assert "was not fully refreshed" in result["error"]
    assert "'shared'" in result["error"] and "'second'" in result["error"]
    assert "pipeline_name" in result["error"]


def test_a_copy_of_one_connector_keeps_the_other_copys_waiting_rows(tmp_path: Path) -> None:
    """Same pipeline name and same dlt source name: the waiting rows cannot be told apart."""
    root = project(tmp_path, "p", entry("first", **SHARED), entry("second", **SHARED))
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "first", shop("shop", 3), native=SHARED)["status"] == "success"
    failed_load(runner, "second", shop("shop", 5))  # rows 4 and 5 wait for 'second'

    refused = sync(runner, "native", "first", shop("shop", 5), native=SHARED, full_refresh=True)

    refusal_named(refused)
    assert dlt.attach("shared").has_pending_data
    assert ids(runner, "first", "orders") == [1, 2, 3]
    # the waiting rows still load, into the schema of the source that extracted them
    assert sync(runner, "native", "second", shop("shop", 5), native=SHARED)["status"] == "success"
    assert ids(runner, "second", "orders") == [4, 5]


def test_a_replace_only_refresh_keeps_the_other_sources_saved_position(tmp_path: Path) -> None:
    """The replace-only path deletes the pipeline folder: the other source's cursor with it."""
    root = project(tmp_path, "p", entry("first", **SHARED), entry("second", **SHARED))
    runner = DltPipelineRunner(root)
    first = sync(runner, "native", "first", shop("one", 3, "replace"), native=SHARED)
    assert first["status"] == "success"
    assert sync(runner, "native", "second", shop("two", 3), native=SHARED)["status"] == "success"

    refused = sync(
        runner, "native", "first", shop("one", 3, "replace"), native=SHARED, full_refresh=True
    )

    refusal_named(refused)
    resources = dlt.attach("shared").state["sources"]["two"]["resources"]
    assert resources["orders"]["incremental"]["id"]["last_value"] == 3
    # so 'second' does not load its rows a second time
    assert sync(runner, "native", "second", shop("two", 3), native=SHARED)["status"] == "success"
    assert ids(runner, "second", "orders") == [1, 2, 3]


def test_case_is_ignored_and_a_disabled_source_counts(tmp_path: Path) -> None:
    """On macOS and Windows `Shared` and `shared` are one folder; a disabled source keeps its state."""
    second = {**entry("second", pipeline_name="Shared"), "enabled": False}
    root = project(tmp_path, "p", entry("first", **SHARED), second)
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "first", shop("one", 3), native=SHARED)["status"] == "success"

    refused = sync(runner, "native", "first", shop("one", 5), native=SHARED, full_refresh=True)

    assert refused["status"] == "failed" and "'second'" in refused["error"]


def test_a_source_with_its_own_pipeline_is_still_refreshed(tmp_path: Path) -> None:
    """Positive control: only a shared pipeline name refuses."""
    root = project(tmp_path, "p", entry("first", **SHARED), entry("second"))
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "first", shop("one", 3), native=SHARED)["status"] == "success"

    refreshed = sync(runner, "native", "first", shop("one", 5), native=SHARED, full_refresh=True)

    assert refreshed["status"] == "success", refreshed.get("error")
    assert ids(runner, "first", "orders") == [1, 2, 3, 4, 5]


def test_a_plain_sync_is_not_refused(tmp_path: Path) -> None:
    root = project(tmp_path, "p", entry("first", **SHARED), entry("second", **SHARED))
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "first", shop("one", 3), native=SHARED)["status"] == "success"
    assert sync(runner, "native", "second", shop("two", 3), native=SHARED)["status"] == "success"


def test_a_source_of_this_sync_counts_like_a_configured_one(tmp_path: Path) -> None:
    """`run_sync` passes the sources it syncs; one not in sources.yml as read still counts."""
    root = project(tmp_path, "p", entry("first", **SHARED))
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "first", shop("one", 3), native=SHARED)["status"] == "success"
    runner.sources_of_this_sync = [DataSource.model_validate(entry("second", **SHARED))]

    refused = sync(runner, "native", "first", shop("one", 5), native=SHARED, full_refresh=True)

    refusal_named(refused)
    assert ids(runner, "first", "orders") == [1, 2, 3]


def printed(capsys: pytest.CaptureFixture[str]) -> str:
    return " ".join(capsys.readouterr().out.split())


def test_a_plain_sync_prints_the_shared_pipeline_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The `dango validate` warning on every plain sync; it refuses nothing."""
    root = project(tmp_path, "p", entry("first", **SHARED), entry("second", **SHARED))
    runner = DltPipelineRunner(root)
    capsys.readouterr()

    result = sync(runner, "native", "first", shop("shop", 3), native=SHARED)

    assert result["status"] == "success"
    out = printed(capsys)
    assert "Sources 'first' and 'second' use the same dlt pipeline name 'shared'" in out
    assert ids(runner, "first", "orders") == [1, 2, 3]


def test_control_no_warning_for_a_pipeline_of_its_own(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = project(tmp_path, "p", entry("first", **SHARED), entry("second"))
    runner = DltPipelineRunner(root)
    capsys.readouterr()

    assert sync(runner, "native", "first", shop("one", 3), native=SHARED)["status"] == "success"

    assert "same dlt pipeline name" not in printed(capsys)
