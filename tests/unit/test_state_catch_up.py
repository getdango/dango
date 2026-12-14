"""tests/unit/test_state_catch_up.py

dlt commits an extract's package (which holds the new pipeline state) before it saves ``state.json``.
When the save fails or the process dies between the two, or a 1.0.14 sync whose load failed put the
old state back beside its kept package, the next extract must not start from the older position:
that package loads anyway, so append rows would be stored twice. Real dlt, real DuckDB.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import dlt
import pytest
from dlt.pipeline.pipeline import Pipeline

from dango.ingestion.state_catch_up import catch_up_state
from tests.factories import failure_cases as fc
from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_injection import KILL_EXIT_CODE

pytestmark = pytest.mark.unit

METHODS = ["dlt", "native"]
LOG_ONCE = Counter((i, f"l{i}") for i in range(1, 9))
EVENTS = Counter((i, f"e{i}.{9 if i == 5 else i}") for i in range(1, 9))
REAL_SAVE = Pipeline._save_state


def _project(tmp_path: Path, method: str) -> Path:
    project = fc.new_project(tmp_path / "project")
    with fc.in_project(project):
        assert scenarios.sync(project, method, scenarios.BEFORE, scenarios.INCREMENTAL)[
            "status"
        ] == ("success")
    return project


def _sync(project: Path, method: str, **kwargs: Any) -> dict[str, Any]:
    with fc.in_project(project):
        return scenarios.sync(project, method, scenarios.NOW, scenarios.INCREMENTAL, **kwargs)


def _sync_with_failed_load(project: Path, method: str) -> None:
    """A sync whose load fails (dlt raises; the runner re-raises or returns a failed result)."""
    try:
        result = _sync(project, method)
    except OSError as exc:
        assert "the warehouse cannot be written" in str(exc)
    else:
        assert result["status"] != "success"


def _pipeline_dir(project: Path) -> Path:
    return project / "dlt_data" / "pipelines" / scenarios.NAME


def _waiting(project: Path) -> list[str]:
    folder = _pipeline_dir(project)
    return sorted(
        p.name
        for kind in ("normalize/extracted", "load/normalized")
        if (folder / kind).is_dir()
        for p in (folder / kind).iterdir()
    )


def _state_version(project: Path) -> int:
    state = json.loads((_pipeline_dir(project) / "state.json").read_text(encoding="utf-8"))
    return int(state["_state_version"])


def _fail_save_once(monkeypatch: pytest.MonkeyPatch, fired: list[str]) -> None:
    """``state.json`` cannot be written once, right after dlt committed a package (a Windows lock)."""

    def save(self: Pipeline, state: Any) -> None:
        if not fired and self.list_extracted_load_packages():
            fired.append(self.pipeline_name)
            raise PermissionError(13, "state.json is locked")
        REAL_SAVE(self, state)

    monkeypatch.setattr(Pipeline, "_save_state", save)


@pytest.mark.parametrize("method", METHODS)
def test_failed_state_save_then_retry_loads_rows_once(
    tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, method)
    fired: list[str] = []
    _fail_save_once(monkeypatch, fired)

    result = _sync(project, method)

    assert fired, "positive control: the save after the commit must fail"
    assert result["status"] == "success"
    assert scenarios.read(project)["log"] == LOG_ONCE
    assert scenarios.read(project)["events"] == EVENTS
    monkeypatch.setattr(Pipeline, "_save_state", REAL_SAVE)
    assert _sync(project, method)["status"] == "success"
    assert scenarios.read(project)["log"] == LOG_ONCE


@pytest.mark.parametrize("method", METHODS)
def test_ctrl_c_between_commit_and_state_save_loads_rows_once(
    tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, method)
    fired: list[str] = []

    def save(self: Pipeline, state: Any) -> None:
        if not fired and self.list_extracted_load_packages():
            fired.append(self.pipeline_name)
            raise KeyboardInterrupt
        REAL_SAVE(self, state)

    monkeypatch.setattr(Pipeline, "_save_state", save)
    try:
        result: Any = _sync(project, method)
    except KeyboardInterrupt:
        result = {"status": "interrupted"}
    assert fired, "positive control: Ctrl+C must arrive after the commit"
    assert result["status"] == "interrupted"
    monkeypatch.setattr(Pipeline, "_save_state", REAL_SAVE)

    assert _sync(project, method)["status"] == "success"

    assert scenarios.read(project)["log"] == LOG_ONCE
    assert scenarios.read(project)["events"] == EVENTS


@pytest.mark.parametrize("method", METHODS)
def test_state_save_that_keeps_failing_never_extracts_twice(
    tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No retry extracts again while ``state.json`` is behind its committed package."""
    project = _project(tmp_path, method)

    def locked_after_commit(self: Pipeline, state: Any) -> None:
        if self.list_extracted_load_packages():
            raise PermissionError(13, "state.json is locked")
        REAL_SAVE(self, state)

    monkeypatch.setattr(Pipeline, "_save_state", locked_after_commit)
    try:
        result: Any = _sync(project, method)
    except OSError:
        result = {"status": "failed"}
    assert result["status"] == "failed"
    assert len(_waiting(project)) == 1, "one package only: no attempt extracted again"
    monkeypatch.setattr(Pipeline, "_save_state", REAL_SAVE)

    assert _sync(project, method)["status"] == "success"

    assert scenarios.read(project)["log"] == LOG_ONCE
    assert scenarios.read(project)["events"] == EVENTS


@pytest.mark.parametrize("method", METHODS)
def test_kill_between_commit_and_state_save_loads_rows_once(tmp_path: Path, method: str) -> None:
    project = _project(tmp_path, method)
    env = {**os.environ, **fc.QUIET_ENV, **fc.project_env(project), "PYTHONUTF8": "1"}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(fc.REPO_ROOT), env.get("PYTHONPATH")]))
    # Our own interpreter and module, fixed arguments
    done = subprocess.run(
        [sys.executable, "-m", "tests.factories.state_save_kill_child", str(project), method],
        cwd=fc.REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=fc.CHILD_TIMEOUT,
        check=False,
    )
    assert done.returncode == KILL_EXIT_CODE, fc.child_end(
        done.returncode, done.stdout + done.stderr
    )
    assert _waiting(project), "positive control: the killed run left its committed package"

    assert _sync(project, method)["status"] == "success"

    assert scenarios.read(project)["log"] == LOG_ONCE
    assert scenarios.read(project)["events"] == EVENTS
    assert _waiting(project) == []


def _failed_load_with_old_state(project: Path, method: str, monkeypatch: pytest.MonkeyPatch) -> int:
    """What a 1.0.14 sync whose load failed leaves: the package waits, the old state is back."""
    old_state = (_pipeline_dir(project) / "state.json").read_bytes()
    old_schemas = _pipeline_dir(project) / "schemas"
    kept_schemas = project / "kept_schemas"
    shutil.copytree(old_schemas, kept_schemas)
    real_load = Pipeline.load

    def failing_load(self: Pipeline, *args: Any, **kwargs: Any) -> Any:
        raise OSError(5, "the warehouse cannot be written")

    monkeypatch.setattr(Pipeline, "load", failing_load)
    _sync_with_failed_load(project, method)
    monkeypatch.setattr(Pipeline, "load", real_load)
    # 1.0.14 put back state.json and schemas/ from its backup and kept the package
    (_pipeline_dir(project) / "state.json").write_bytes(old_state)
    shutil.rmtree(old_schemas)
    shutil.copytree(kept_schemas, old_schemas)
    return json.loads(old_state)["_state_version"]


@pytest.mark.parametrize("method", METHODS)
def test_upgrade_after_a_failed_1014_load_loads_rows_once(
    tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, method)
    old_version = _failed_load_with_old_state(project, method, monkeypatch)
    assert _waiting(project), "positive control: the failed load's package waits"
    assert _state_version(project) == old_version
    assert scenarios.read(project)["log"] == Counter((i, f"l{i}") for i in range(1, 6))

    assert _sync(project, method)["status"] == "success"

    assert scenarios.read(project)["log"] == LOG_ONCE
    assert scenarios.read(project)["events"] == EVENTS
    assert _sync(project, method)["status"] == "success"
    assert scenarios.read(project)["log"] == LOG_ONCE


@pytest.mark.parametrize("method", METHODS)
def test_state_that_cannot_be_caught_up_stops_before_extracting(
    tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, method)
    _failed_load_with_old_state(project, method, monkeypatch)
    before = scenarios.read(project)

    def locked(self: Pipeline, state: Any) -> None:
        raise PermissionError(13, "state.json is locked")

    monkeypatch.setattr(Pipeline, "_save_state", locked)
    result = _sync(project, method)

    assert result["status"] == "failed"
    assert "behind data an earlier run left waiting" in result["error"]
    assert scenarios.read(project) == before  # nothing loaded, nothing extracted twice
    monkeypatch.setattr(Pipeline, "_save_state", REAL_SAVE)
    assert _sync(project, method)["status"] == "success"
    assert scenarios.read(project)["log"] == LOG_ONCE


@pytest.mark.parametrize("method", METHODS)
def test_newest_of_two_waiting_packages_sets_the_position(
    tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed load's package (state kept) waits, then the next run's save fails after its commit."""
    project = _project(tmp_path, method)
    real_load = Pipeline.load

    def failing_load(self: Pipeline, *args: Any, **kwargs: Any) -> Any:
        raise OSError(5, "the warehouse cannot be written")

    monkeypatch.setattr(Pipeline, "load", failing_load)
    _sync_with_failed_load(project, method)
    monkeypatch.setattr(Pipeline, "load", real_load)
    assert len(_waiting(project)) == 1
    fired: list[str] = []
    _fail_save_once(monkeypatch, fired)
    more = {**scenarios.NOW, "log": list(range(1, 11))}

    with fc.in_project(project):
        result = scenarios.sync(project, method, more, scenarios.INCREMENTAL)

    assert fired, "positive control: the save after the commit must fail"
    assert result["status"] == "success"
    assert scenarios.read(project)["log"] == Counter((i, f"l{i}") for i in range(1, 11))


@pytest.mark.parametrize("method", METHODS)
def test_state_that_matches_its_waiting_package_is_not_rewritten(
    tmp_path: Path, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1.0.15 keeps the state of a failed load's package: nothing to catch up, the file stays."""
    project = _project(tmp_path, method)
    real_load = Pipeline.load

    def failing_load(self: Pipeline, *args: Any, **kwargs: Any) -> Any:
        raise OSError(5, "the warehouse cannot be written")

    monkeypatch.setattr(Pipeline, "load", failing_load)
    _sync_with_failed_load(project, method)
    monkeypatch.setattr(Pipeline, "load", real_load)
    assert _waiting(project)
    with fc.in_project(project):
        pipeline = dlt.pipeline(pipeline_name=scenarios.NAME)
        before = (_pipeline_dir(project) / "state.json").read_bytes()
        assert catch_up_state(pipeline) is None
        assert (_pipeline_dir(project) / "state.json").read_bytes() == before
    assert _sync(project, method)["status"] == "success"
    assert scenarios.read(project)["log"] == LOG_ONCE


def test_no_waiting_package_changes_nothing(tmp_path: Path) -> None:
    project = _project(tmp_path, "dlt")
    with fc.in_project(project):
        pipeline = dlt.pipeline(pipeline_name=scenarios.NAME)
        before = (_pipeline_dir(project) / "state.json").read_bytes()
        assert catch_up_state(pipeline) is None
        assert (_pipeline_dir(project) / "state.json").read_bytes() == before


def test_unreadable_package_state_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, "dlt")
    _failed_load_with_old_state(project, "dlt", monkeypatch)
    for package in (_pipeline_dir(project) / "load" / "normalized").iterdir():
        (package / "load_package_state.json").write_text("{not json", encoding="utf-8")
    with fc.in_project(project):
        pipeline = dlt.pipeline(pipeline_name=scenarios.NAME)
        before = (_pipeline_dir(project) / "state.json").read_bytes()
        assert catch_up_state(pipeline) is None
        assert (_pipeline_dir(project) / "state.json").read_bytes() == before


def test_failed_state_save_in_staged_full_refresh_loads_rows_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staged reload's own pipeline retries its extract too: it must not extract twice."""
    project = _project(tmp_path, "dlt")
    fired: list[str] = []
    _fail_save_once(monkeypatch, fired)

    result = _sync(project, "dlt", full_refresh=True)

    assert fired, "positive control: the save after the commit must fail"
    assert result["status"] == "success"
    assert scenarios.read(project)["log"] == LOG_ONCE
    assert scenarios.read(project)["events"] == EVENTS
