"""tests/unit/test_sync_state_combined_order.py

The order of the checks at the start of a sync in an upgraded project, in the default layout (no
``DLT_DATA_DIR``): the 1.0.14 position is copied into ``<project>/.dlt/pipelines`` first, then the
missing-state refusal, then A13's moved-source refusal (it reads the saved dataset from the
project's folder, so it must run after the copy), then ``dlt.pipeline()``; T3's unfinished undo is
finished from the project's folder before the run's own state backup. Real dlt and DuckDB, both
sync methods.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from dango.ingestion import undo_run
from dango.ingestion.pipeline_home import machine_pipelines_dir, project_pipelines_dir
from tests.factories import undo_scenarios as ud
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.failure_cases import new_project
from tests.factories.full_refresh_runs import entry_of, error_of, source_of
from tests.unit.test_shared_dataset_plain_sync import ok, pair, rows, sync

pytestmark = pytest.mark.unit

NATIVE = "dlt_native"
THEIRS = [101, 102, 103, 104]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


@contextmanager
def as_1014() -> Iterator[None]:
    """Dango 1.0.14's layout: every project's state in dlt's machine-wide folder."""
    with pytest.MonkeyPatch.context() as m:
        m.setenv("DLT_DATA_DIR", str(machine_pipelines_dir().parent))
        yield


def snapshot(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def saved_dataset_of(root: Path, name: str) -> str:
    state = json.loads((project_pipelines_dir(root) / name / "state.json").read_text("utf-8"))
    return str(state["dataset_name"])


class TestMovedSourceAfterTheUpgrade:
    """A13 x adoption: b loaded into the shared dataset with 1.0.14, then moved to its own."""

    def test_its_first_upgraded_sync_is_refused_and_its_full_refresh_is_the_way_out(
        self, tmp_path: Path
    ) -> None:
        root, a, b = pair(tmp_path)
        store = list(THEIRS)
        with as_1014():
            ok(sync(root, b, {"events": store}, incremental=True))
        machine = snapshot(machine_pipelines_dir())
        project(tmp_path, "p", entry_of(NATIVE, "a", "shared"), entry_of(NATIVE, "b", "b_own"))
        b_own = source_of(NATIVE, "b", "b_own")
        store.append(105)

        # Copied in first, so A13 sees the 1.0.14 position's dataset: refused, nothing changed
        refused = sync(root, b_own, {"events": store}, incremental=True)
        assert "its dataset_name changed from shared to b_own" in error_of(refused, "b")
        assert saved_dataset_of(root, "b") == "shared"
        assert rows(root, "shared") == {"events": THEIRS}

        # The way out it names; afterwards plain syncs continue from the project's own state
        # (never the stale 1.0.14 copy, which still names `shared`)
        ok(sync(root, b_own, {"events": store}, incremental=True, full_refresh=True))
        assert saved_dataset_of(root, "b") == "b_own"
        store.append(106)
        ok(sync(root, b_own, {"events": store}, incremental=True))
        assert rows(root, "b_own") == {"events": [*THEIRS, 105, 106]}
        assert snapshot(machine_pipelines_dir()) == machine

    def test_the_registry_method_checks_after_the_copy_too(self, tmp_path: Path) -> None:
        # `a` was a dlt_native source in `shared` under 1.0.14; it is now a registry source
        root, a, b = pair(tmp_path)
        with as_1014():
            ok(sync(root, a, {"events": [1, 2, 3]}))
            ok(sync(root, b, {"events": THEIRS}))
        project(tmp_path, "p", entry_of("registry", "a"), entry_of(NATIVE, "b", "shared"))

        summary = sync(root, source_of("registry", "a"), {"events": [1, 2, 3]})

        assert "its dataset_name changed from shared to raw_a" in error_of(summary, "a")
        assert saved_dataset_of(root, "a") == "shared"
        assert rows(root, "shared") == {"events": [1, 2, 3, *THEIRS]}


@pytest.mark.parametrize("method", ud.METHODS)
class TestUnfinishedUndoAfterTheUpgrade:
    """T3 x adoption: the first upgraded sync is refused and stopped inside its undo."""

    def test_the_next_sync_finishes_it_from_the_projects_folder(
        self, tmp_path: Path, method: str
    ) -> None:
        root = new_project(tmp_path / "project")
        with as_1014():
            assert ud.sync(root, method, ud.BEFORE)["status"] == "success"
        machine = snapshot(machine_pipelines_dir())

        real = undo_run.put_back_state
        calls: list[int] = []

        def put_then_interrupt(*args: Any) -> None:
            real(*args)
            if not calls:
                calls.append(1)
                raise KeyboardInterrupt

        with patch.object(undo_run, "put_back_state", put_then_interrupt):
            try:
                result = ud.sync(root, method, ud.REFUSED)
            except KeyboardInterrupt:
                result = {"status": "interrupted"}
        assert result["status"] in ("interrupted", "failed"), result
        assert calls, "the undo never ran"
        (backup,) = ud.backups(root)
        assert backup.parent == project_pipelines_dir(root)  # in the project, after the copy
        assert (backup / "undo.json").exists()

        assert ud.sync(root, method, ud.GOOD)["status"] == "success"
        assert ud.rows(root) == ud.GOOD  # the 1.0.14 position continued: nothing twice or missing
        assert ud.backups(root) == []
        assert snapshot(machine_pipelines_dir()) == machine
        assert not os.environ.get("DLT_DATA_DIR")
