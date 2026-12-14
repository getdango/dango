"""tests/unit/test_full_refresh_staging_pipeline_name.py

A staged `--full-refresh` of source `a` reloads through a dlt pipeline called
`a_fullrefresh_staging` and deletes that pipeline's folder before and after. It must never delete
the folder of another pipeline of that name: another source's saved positions and waiting rows.
Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import dlt
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.dlt_state_projects import entry, named_source, pipelines_dir, project
from tests.factories.empty_guard_runs import METHODS, ids, sync

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("machine_wide_dlt_state")]

STAGING = "a_fullrefresh_staging"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def a_entry(method: str) -> dict[str, Any]:
    return entry("a") if method == "native" else {"name": "a", "type": "chess"}


def cursor(pipeline_name: str, dlt_source: str) -> Any:
    state = dlt.attach(pipeline_name).state["sources"][dlt_source]["resources"]
    return state["events"]["incremental"]["updated_at"]["last_value"]


def dataset_of_folder(name: str) -> str:
    state = json.loads((pipelines_dir() / name / "state.json").read_text(encoding="utf-8"))
    return str(state["dataset_name"])


@pytest.mark.parametrize("method", METHODS)
def test_another_sources_pipeline_of_that_name_is_kept(tmp_path: Path, method: str) -> None:
    root = project(tmp_path, "p", a_entry(method), entry("b", pipeline_name=STAGING))
    runner = DltPipelineRunner(root)
    assert sync(runner, method, "a", named_source("a", 3))["status"] == "success"
    b = {"pipeline_name": STAGING}
    assert sync(runner, "native", "b", named_source("b", 3), native=b)["status"] == "success"
    assert cursor(STAGING, "b") == 3

    refused = sync(runner, method, "a", named_source("a", 5), full_refresh=True)

    assert refused["status"] == "failed"
    assert STAGING in refused["error"] and "'b'" in refused["error"]
    assert "pipeline_name" in refused["error"]
    assert cursor(STAGING, "b") == 3  # b's saved position is still there
    assert ids(runner, "a", "events") == [1, 2, 3]  # not refreshed
    # b's next plain sync loads only its new rows, once
    assert sync(runner, "native", "b", named_source("b", 5), native=b)["status"] == "success"
    assert ids(runner, "b", "events") == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("method", METHODS)
def test_a_folder_of_that_name_holding_another_pipeline_is_kept(
    tmp_path: Path, method: str
) -> None:
    """Not in sources.yml (a removed source, another project): its state names another dataset."""
    root = project(tmp_path, "p", a_entry(method))
    runner = DltPipelineRunner(root)
    assert sync(runner, method, "a", named_source("a", 3))["status"] == "success"
    elsewhere = dlt.pipeline(
        pipeline_name=STAGING,
        destination=dlt.destinations.duckdb(credentials=str(tmp_path / "other.duckdb")),
        dataset_name="raw_elsewhere",
    )
    elsewhere.run(named_source("elsewhere", 2))

    refused = sync(runner, method, "a", named_source("a", 5), full_refresh=True)

    assert refused["status"] == "failed"
    assert STAGING in refused["error"] and "raw_elsewhere" in refused["error"]
    assert dataset_of_folder(STAGING) == "raw_elsewhere"
    assert cursor(STAGING, "elsewhere") == 2
    assert ids(runner, "a", "events") == [1, 2, 3]


@pytest.mark.parametrize("method", METHODS)
def test_a_staging_folder_an_earlier_refresh_left_is_still_cleared(
    tmp_path: Path, method: str
) -> None:
    """Positive control: Dango's own leftover (its dataset is the refresh's staging schema)."""
    root = project(tmp_path, "p", a_entry(method))
    runner = DltPipelineRunner(root)
    assert sync(runner, method, "a", named_source("a", 3))["status"] == "success"
    with contextlib.chdir(root):  # Dango makes its staging pipeline from the project root
        leftover = dlt.pipeline(
            pipeline_name=STAGING,
            destination=dlt.destinations.duckdb(credentials=str(tmp_path / "other.duckdb")),
            dataset_name="raw_a_fullrefresh_staging",
        )
        leftover.extract(named_source("a", 2))
    assert (pipelines_dir() / STAGING).exists()

    refreshed = sync(runner, method, "a", named_source("a", 5), full_refresh=True)

    assert refreshed["status"] == "success", refreshed.get("error")
    assert ids(runner, "a", "events") == [1, 2, 3, 4, 5]
    assert not (pipelines_dir() / STAGING).exists()


def test_a_staging_folder_1_0_14_left_under_the_configured_dataset_name_is_cleared(
    tmp_path: Path,
) -> None:
    """1.0.14 named its staging dataset from the configured name, which state.json keeps as is.

    `Raw-Dash_fullrefresh_staging` is the schema dlt writes as `raw_dash_fullrefresh_staging`: the
    refresh's own staging schema, so the folder is Dango's leftover and is cleared.
    """
    dash = {"dataset_name": "Raw-Dash"}
    root = project(tmp_path, "p", entry("dash", **dash))
    runner = DltPipelineRunner(root)
    synced = sync(runner, "native", "dash", named_source("dash", 3), native=dash)
    assert synced["status"] == "success"
    with contextlib.chdir(root):  # 1.0.14 made it while the sync ran in the project root
        leftover = dlt.pipeline(
            pipeline_name="dash_fullrefresh_staging",
            destination=dlt.destinations.duckdb(credentials=str(tmp_path / "other.duckdb")),
            dataset_name="Raw-Dash_fullrefresh_staging",
        )
        leftover.extract(named_source("dash", 2))
    assert dataset_of_folder("dash_fullrefresh_staging") == "Raw-Dash_fullrefresh_staging"

    refreshed = sync(
        runner, "native", "dash", named_source("dash", 5), native=dash, full_refresh=True
    )

    assert refreshed["status"] == "success", refreshed.get("error")
    assert ids(runner, "dash", "events") == [1, 2, 3, 4, 5]
    assert not (pipelines_dir() / "dash_fullrefresh_staging").exists()
