"""tests/unit/test_full_refresh_removed_resource_way_out.py

N16: rows of a resource wait in a package whose load fails every time, and the user has removed
that resource (or left it out of the selection). The plain sync keeps failing, and the full
refresh is refused because it would discard those rows. The refusal must name the way out that
works (the full refresh with the resource included) and warn off deleting the pipeline folder,
after which both syncs are refused. Real dlt pipelines against a local DuckDB; the repeated load
failure is injected.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import duckdb
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, sync

pytestmark = pytest.mark.unit

_SOURCES = (
    "version: '1.0'\nsources:\n  - name: ev\n    type: csv\n    csv:\n"
    "      directory: data/uploads\n"
)


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def _source(n: int, *, with_r: bool = True) -> Any:
    @dlt.resource(name="a", write_disposition="append")
    def a(updated_at: Any = dlt.sources.incremental("updated_at", initial_value=0)) -> Any:
        for i in range(1, n + 1):
            yield {"id": i, "updated_at": i}

    @dlt.resource(name="r", write_disposition="append")
    def r(updated_at: Any = dlt.sources.incremental("updated_at", initial_value=0)) -> Any:
        for i in range(1, n + 1):
            yield {"id": i, "updated_at": i}

    @dlt.source(name="ev")
    def s() -> Any:
        return (a, r) if with_r else (a,)

    return s()


def _ids(runner: DltPipelineRunner, table: str) -> list[int]:
    con = duckdb.connect(str(runner.duckdb_path), read_only=True)
    try:
        return sorted(x[0] for x in con.execute(f"SELECT id FROM raw_ev.{table}").fetchall())
    finally:
        con.close()


def _rows_of_r_waiting(tmp_path: Path, method: str) -> DltPipelineRunner:
    """Run 1 loads a and r; run 2's load fails, so its package (rows of a and r) waits."""
    (tmp_path / "data").mkdir(exist_ok=True)
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, "ev", _source(2))["status"] == "success"
    with (
        patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("load fails")),
        pytest.raises(RuntimeError, match="load fails"),
    ):
        sync(runner, method, "ev", _source(4))
    return runner


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("method", METHODS)
def test_a_removed_resource_is_named_with_the_way_out(tmp_path: Path, method: str) -> None:
    runner = _rows_of_r_waiting(tmp_path, method)
    refused = sync(runner, method, "ev", _source(5, with_r=False), full_refresh=True)
    assert refused["status"] == "failed"
    text = _flat(refused["error"])
    assert "If that sync keeps failing on them, run the full refresh with r included" in text
    assert "r is no longer part of this source: add it back for that one full refresh" in text
    assert "Do not delete the pipeline folder instead: it is not a way past this" in text
    assert "on a server the next sync starts over and loads rows a second time" in text
    assert _ids(runner, "a") == [1, 2] and _ids(runner, "r") == [1, 2]  # nothing changed


@pytest.mark.parametrize("method", METHODS)
def test_the_way_out_it_names_works(tmp_path: Path, method: str) -> None:
    """Following the text: r added back for one full refresh, then removed again."""
    runner = _rows_of_r_waiting(tmp_path, method)
    assert sync(runner, method, "ev", _source(5), full_refresh=True)["status"] == "success"
    assert _ids(runner, "a") == [1, 2, 3, 4, 5]
    assert _ids(runner, "r") == [1, 2, 3, 4, 5]
    assert sync(runner, method, "ev", _source(6, with_r=False))["status"] == "success"
    assert _ids(runner, "a") == [1, 2, 3, 4, 5, 6]
    assert _ids(runner, "r") == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("method", METHODS)
def test_a_resource_left_out_of_the_selection_is_not_called_removed(
    tmp_path: Path, method: str
) -> None:
    runner = _rows_of_r_waiting(tmp_path, method)
    narrowed = _source(5).with_resources("a")
    refused = sync(runner, method, "ev", narrowed, full_refresh=True)
    text = _flat(refused["error"])
    assert "If that sync keeps failing on them, run the full refresh with r included" in text
    assert "no longer part of this source" not in text


@pytest.mark.parametrize("method", METHODS)
def test_deleting_the_folder_on_a_server_loads_rows_twice(tmp_path: Path, method: str) -> None:
    """Pins the server half of the warning (``DLT_DATA_DIR`` set, as on a server)."""
    runner = _rows_of_r_waiting(tmp_path, method)
    shutil.rmtree(tmp_path / "dlt_data" / "pipelines" / "ev")
    assert sync(runner, method, "ev", _source(5, with_r=False))["status"] == "success"
    assert _ids(runner, "a") == [1, 1, 2, 2, 3, 4, 5]


@pytest.mark.parametrize("method", METHODS)
def test_deleting_the_folder_locally_leaves_both_syncs_refused(
    tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins the local half of the warning (no ``DLT_DATA_DIR``: the project's own folder)."""
    monkeypatch.delenv("DLT_DATA_DIR")
    (tmp_path / ".dango").mkdir()
    (tmp_path / ".dango" / "sources.yml").write_text(_SOURCES, encoding="utf-8")
    runner = _rows_of_r_waiting(tmp_path, method)
    shutil.rmtree(tmp_path / ".dlt" / "pipelines" / "ev")
    assert sync(runner, method, "ev", _source(5, with_r=False))["status"] == "failed"
    refresh = sync(runner, method, "ev", _source(5, with_r=False), full_refresh=True)
    assert refresh["status"] == "failed"
    assert _ids(runner, "a") == [1, 2] and _ids(runner, "r") == [1, 2]
