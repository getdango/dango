"""tests/unit/test_sync_state_never_run.py

A pipeline folder that exists is not yet a saved position. A full refresh makes its folder (dlt's
never-run ``state.json``: ``_state_version`` 0, ``_local.first_run`` true) before it extracts; when
it then fails or is refused, the next plain sync must still be refused, never start from nothing
over rows the warehouse already holds (PR-922 review r3, P1). Real dlt and DuckDB, default layout.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import dlt
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.pipeline_home import MISSING_STATE_ERROR_TYPE, machine_pipelines_dir
from tests.factories.dlt_state_projects import entry, ids, isolate_home, project, run_sync
from tests.factories.empty_guard_runs import METHODS
from tests.factories.empty_guard_runs import sync as sync_source
from tests.factories.full_refresh_runs import error_of
from tests.unit.test_shared_dataset_plain_sync import ok, pair, rows, sync

pytestmark = pytest.mark.unit

NAME = "ev"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def as_1014(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    m = monkeypatch
    m.setenv("DLT_DATA_DIR", str(machine_pipelines_dir().parent))
    return m


def failing_source() -> Any:
    """The source of `run_sync`, failing in its extract (an upstream 503)."""

    @dlt.resource(name="events", write_disposition="append")
    def events(cursor: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield {"id": 1}
        raise RuntimeError("503 from the source")

    @dlt.source(name=NAME)
    def src() -> Any:
        yield events

    return src()


def state_of(root: Path, name: str) -> dict[str, Any]:
    return json.loads((root / ".dlt" / "pipelines" / name / "state.json").read_text("utf-8"))


@pytest.mark.parametrize("method", METHODS)
def test_a_full_refresh_that_fails_leaves_no_position_to_continue_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Repro 1: moved project, the advised full refresh fails, then a plain (scheduled) sync."""
    old = project(tmp_path, "p", entry(NAME))
    with monkeypatch.context() as m:
        as_1014(m)
        assert run_sync(old, method, NAME, 5)["status"] == "success"
    root = tmp_path / "moved"
    old.rename(root)

    refused = run_sync(root, method, NAME, 8)
    assert refused["error_type"] == MISSING_STATE_ERROR_TYPE
    try:
        failed = sync_source(
            DltPipelineRunner(root), method, NAME, failing_source(), full_refresh=True
        )
        assert failed["status"] == "failed"
    except Exception as exc:  # either method may raise the source's error
        assert "503" in str(exc)
    assert state_of(root, NAME)["_state_version"] == 0  # dlt's never-run state was left behind

    again = run_sync(root, method, NAME, 8)
    assert again["status"] == "failed"
    assert again["error_type"] == MISSING_STATE_ERROR_TYPE
    assert ids(root, NAME) == upto(5)  # nothing loaded twice

    assert run_sync(root, method, NAME, 8, full_refresh=True)["status"] == "success"
    assert ids(root, NAME) == upto(8)
    assert run_sync(root, method, NAME, 10)["status"] == "success"
    assert ids(root, NAME) == upto(10)


def test_a_full_refresh_a13_refuses_leaves_no_position_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repro 2: renamed project; the full refresh is refused (shares the dataset); plain sync."""
    first, a, b = pair(tmp_path)
    with monkeypatch.context() as m:
        as_1014(m)
        ok(sync(first, b, {"events": [101, 102]}, incremental=True))
        ok(sync(first, a, {"events": [1, 2, 3]}, incremental=True))
    root = tmp_path / "renamed"
    first.rename(root)
    before = rows(root, "shared")

    assert "no saved sync position" in error_of(sync(root, a, {"events": [1, 2, 3, 4]}), "a")
    refreshed = sync(root, a, {"events": [1, 2, 3, 4]}, incremental=True, full_refresh=True)
    assert refreshed["failed_count"] == 1  # A13: it shares the dataset with b
    assert (root / ".dlt" / "pipelines" / "a").is_dir()

    again = sync(root, a, {"events": [1, 2, 3, 4]}, incremental=True)
    assert "no saved sync position" in error_of(again, "a")
    assert rows(root, "shared") == before  # nothing loaded twice


@pytest.mark.parametrize("method", METHODS)
def test_a_restore_that_set_aside_only_a_never_run_folder_does_not_exempt_the_sync(
    tmp_path: Path, method: str
) -> None:
    """A set-aside folder with a position exempts the sync (the restore warns); one without, not."""
    import shutil

    root = project(tmp_path, "p", entry(NAME))
    assert run_sync(root, method, NAME, 5)["status"] == "success"
    pipelines = root / ".dlt" / "pipelines"
    never_run = state_of(root, NAME)
    never_run["_state_version"] = 0
    shutil.rmtree(pipelines / NAME)
    aside = pipelines / f"{NAME}.pre-restore-20260101-000000"
    aside.mkdir()
    (aside / "state.json").write_text(json.dumps(never_run), encoding="utf-8")

    refused = run_sync(root, method, NAME, 8)
    assert refused["error_type"] == MISSING_STATE_ERROR_TYPE
    assert ids(root, NAME) == upto(5)


def no_state_source(shape: str, n: int) -> Any:
    """A source whose dlt state holds nothing (no cursor): append, scd2, a replace table beside an
    append one (mixed), or replace only."""
    scd2 = {"disposition": "merge", "strategy": "scd2"}
    disposition: Any = {"append": "append", "mixed": "append", "scd2": scd2}.get(shape, "replace")

    @dlt.resource(name="events", write_disposition=disposition, primary_key="id")
    def events() -> Any:
        yield from ({"id": i, "v": n} for i in range(1, n + 1))

    @dlt.resource(name="dims", write_disposition="replace")
    def dims() -> Any:
        yield from ({"id": i} for i in range(1, n + 1))

    @dlt.source(name=NAME)
    def src() -> Any:
        yield events
        if shape == "mixed":
            yield dims

    return src()


@pytest.mark.parametrize("shape", ["append", "scd2", "mixed"])
@pytest.mark.parametrize("method", METHODS)
def test_the_full_refresh_the_refusal_names_lets_a_source_without_state_sync_again(
    tmp_path: Path, method: str, shape: str
) -> None:
    """Review r4 Q1: no cursor, so nothing is staged; the refresh must still save a position."""
    import shutil

    root = project(tmp_path, "p", entry(NAME))

    def run(n: int, **kw: Any) -> dict[str, Any]:
        return sync_source(DltPipelineRunner(root), method, NAME, no_state_source(shape, n), **kw)

    assert run(3)["status"] == "success"
    shutil.rmtree(root / ".dlt" / "pipelines" / NAME)  # a project moved without its .dlt
    assert run(3)["error_type"] == MISSING_STATE_ERROR_TYPE

    assert run(3, full_refresh=True)["status"] == "success"
    assert state_of(root, NAME)["_state_version"] > 0
    result = run(4)
    assert result["status"] == "success", result.get("error")


@pytest.mark.parametrize("method", METHODS)
def test_a_replace_only_source_without_state_is_never_refused(tmp_path: Path, method: str) -> None:
    """No position needed: each sync replaces its table, so it never enters the refusal."""
    import shutil

    root = project(tmp_path, "p", entry(NAME))

    def run(n: int, **kw: Any) -> dict[str, Any]:
        return sync_source(
            DltPipelineRunner(root), method, NAME, no_state_source("replace", n), **kw
        )

    assert run(3)["status"] == "success"
    shutil.rmtree(root / ".dlt" / "pipelines" / NAME)
    assert run(4)["status"] == "success"
    assert run(5, full_refresh=True)["status"] == "success"
    assert run(6)["status"] == "success"
    assert ids(root, NAME) == upto(6)
