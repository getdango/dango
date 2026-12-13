"""tests/unit/test_per_project_sync_state.py

Each project keeps its own dlt pipeline folders in `<project>/.dlt/pipelines` (A09, R6b, D09, the
copy/move half of B04). Real dlt pipelines against a local DuckDB under a throwaway HOME, both sync
methods. The "1.0.14 layout" is made by syncing with `DLT_DATA_DIR` pointing at dlt's machine-wide
folder: the same dlt version writes the same folder there, created from the project root, exactly as
1.0.14 did with no `DLT_DATA_DIR`.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from dango.ingestion.pipeline_home import (
    GITIGNORE_TEXT,
    MISSING_STATE_ERROR_TYPE,
    adopt_machine_state,
    machine_pipelines_dir,
    owns_pipeline_dir,
    project_pipelines_dir,
)
from dango.ingestion.sources.setup_lifecycle import remove_source
from tests.factories.dlt_state_projects import (
    db_clean,
    entry,
    ids,
    isolate_home,
    named_source,
    project,
    run_sync,
    write_sources,
)
from tests.factories.empty_guard_runs import METHODS, sync

pytestmark = pytest.mark.unit

NAME = "ev"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    isolate_home(monkeypatch, home)
    return home


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def legacy_sync(root: Path, method: str, rows: int, monkeypatch: pytest.MonkeyPatch, **kw: Any):
    """A sync that keeps its state where 1.0.14 kept it: dlt's machine-wide folder."""
    with monkeypatch.context() as m:
        m.setenv("DLT_DATA_DIR", str(machine_pipelines_dir().parent))
        return run_sync(root, method, NAME, rows, **kw)


def state_bytes(folder: Path) -> bytes:
    return (folder / "state.json").read_bytes()


@pytest.mark.parametrize("method", METHODS)
class TestTwoProjectsWithOneSourceName:
    """A09: each project syncs its own history; neither takes the other's cursor."""

    def test_second_project_loads_full_history(self, tmp_path: Path, method: str) -> None:
        p1 = project(tmp_path, "shop", entry(NAME))
        p2 = project(tmp_path, "shop-dev", entry(NAME))
        assert run_sync(p1, method, NAME, 5)["status"] == "success"

        assert run_sync(p2, method, NAME, 8)["status"] == "success"
        assert ids(p2, NAME) == upto(8)

        assert run_sync(p1, method, NAME, 10)["status"] == "success"
        assert ids(p1, NAME) == upto(10)
        assert run_sync(p2, method, NAME, 10)["status"] == "success"
        assert ids(p2, NAME) == upto(10)

    def test_state_lives_in_each_project(self, tmp_path: Path, method: str) -> None:
        p1 = project(tmp_path, "a", entry(NAME))
        assert run_sync(p1, method, NAME, 3)["status"] == "success"
        assert (p1 / ".dlt" / "pipelines" / NAME / "state.json").is_file()
        assert (p1 / ".dlt" / "pipelines" / ".gitignore").read_text() == GITIGNORE_TEXT
        assert not (machine_pipelines_dir() / NAME).exists()

    def test_one_projects_remove_and_clean_never_touch_the_other(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """R6b: remove + `db clean` in one project leaves the other's state folder alone."""
        p1 = project(tmp_path, "a", entry(NAME))
        p2 = project(tmp_path, "b", entry(NAME))
        assert run_sync(p1, method, NAME, 3)["status"] == "success"
        assert run_sync(p2, method, NAME, 8)["status"] == "success"
        before = state_bytes(p2 / ".dlt" / "pipelines" / NAME)

        remove_source(p1, NAME, force=True)
        assert db_clean(p1, monkeypatch).exit_code == 0
        assert not (p1 / ".dlt" / "pipelines" / NAME).exists()

        assert state_bytes(p2 / ".dlt" / "pipelines" / NAME) == before
        assert run_sync(p2, method, NAME, 9)["status"] == "success"
        assert ids(p2, NAME) == upto(9)

    def test_one_projects_full_refresh_never_touches_the_other(
        self, tmp_path: Path, method: str
    ) -> None:
        """R6b: a full refresh in one project leaves the other's state folder alone."""
        p1 = project(tmp_path, "a", entry(NAME))
        p2 = project(tmp_path, "b", entry(NAME))
        assert run_sync(p1, method, NAME, 3)["status"] == "success"
        assert run_sync(p2, method, NAME, 8)["status"] == "success"
        before = state_bytes(p2 / ".dlt" / "pipelines" / NAME)

        assert run_sync(p1, method, NAME, 4, full_refresh=True)["status"] == "success"

        assert state_bytes(p2 / ".dlt" / "pipelines" / NAME) == before
        assert run_sync(p2, method, NAME, 9)["status"] == "success"
        assert ids(p2, NAME) == upto(9)


@pytest.mark.parametrize("method", METHODS)
class TestUpgradeFromTheMachineWideFolder:
    def test_first_sync_continues_from_the_1014_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        machine = machine_pipelines_dir() / NAME
        kept = state_bytes(machine)
        assert not (root / ".dlt" / "pipelines").exists()

        assert run_sync(root, method, NAME, 8)["status"] == "success"

        assert ids(root, NAME) == upto(8)  # 6-8 loaded, 1-5 not again
        assert (root / ".dlt" / "pipelines" / NAME / "state.json").is_file()
        assert state_bytes(machine) == kept  # never changed or deleted

    def test_a_pending_package_of_a_failed_1014_load_comes_along(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        with monkeypatch.context() as m:
            m.setenv("DLT_DATA_DIR", str(machine_pipelines_dir().parent))
            from tests.factories.dlt_state_projects import failed_load

            failed_load(root, method, NAME, 8)  # 6-8 extracted, waiting

        assert run_sync(root, method, NAME, 10)["status"] == "success"
        assert ids(root, NAME) == upto(10)

    def test_downgrade_with_the_project_folder_continues_exactly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """Going back to 1.0.14 with DLT_DATA_DIR=<project>/.dlt uses the project's own state."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        with monkeypatch.context() as m:
            m.setenv("DLT_DATA_DIR", str(root / ".dlt"))
            assert run_sync(root, method, NAME, 10)["status"] == "success"
        assert ids(root, NAME) == upto(10)

    def test_downgrade_without_it_still_syncs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """Plain 1.0.14 finds its own folder unchanged: it syncs (from the older position)."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        assert legacy_sync(root, method, 8, monkeypatch)["status"] == "success"
        # rows 6-8 again for this append table: the documented reason to set DLT_DATA_DIR
        assert ids(root, NAME) == sorted(upto(8) + [6, 7, 8])

    def test_two_projects_that_shared_one_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """The folder goes with the project that created it; the other one is refused, not guessed."""
        p1 = project(tmp_path, "shop", entry(NAME))
        p2 = project(tmp_path, "shop-dev", entry(NAME))
        assert legacy_sync(p1, method, 5, monkeypatch)["status"] == "success"
        assert legacy_sync(p2, method, 7, monkeypatch)["status"] == "success"  # took p1's cursor
        machine = machine_pipelines_dir() / NAME
        kept = state_bytes(machine)
        p2_rows = ids(p2, NAME)

        assert run_sync(p1, method, NAME, 8)["status"] == "success"
        refused = run_sync(p2, method, NAME, 8)

        assert refused["status"] == "failed"
        assert refused["error_type"] == MISSING_STATE_ERROR_TYPE
        assert "--full-refresh" in refused["error"] and str(machine) in refused["error"]
        assert ids(p2, NAME) == p2_rows  # nothing loaded
        assert not (p2 / ".dlt" / "pipelines" / NAME).exists()
        assert state_bytes(machine) == kept
        assert run_sync(p2, method, NAME, 8, full_refresh=True)["status"] == "success"
        assert ids(p2, NAME) == upto(8)
        assert run_sync(p2, method, NAME, 9)["status"] == "success"
        assert ids(p2, NAME) == upto(9)

    def test_clean_before_the_first_sync_never_brings_the_old_cursor_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        remove_source(root, NAME, force=True)
        assert db_clean(root, monkeypatch).exit_code == 0
        write_sources(root, entry(NAME))

        assert run_sync(root, method, NAME, 5)["status"] == "success"
        assert ids(root, NAME) == upto(5)
        assert (machine_pipelines_dir() / NAME).is_dir()  # the machine-wide copy is never deleted


@pytest.mark.parametrize("method", METHODS)
class TestCopiedOrMovedProject:
    def test_a_copy_with_its_state_continues(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry(NAME))
        assert run_sync(root, method, NAME, 5)["status"] == "success"
        copy = tmp_path / "copy"
        shutil.copytree(root, copy)

        assert run_sync(copy, method, NAME, 8)["status"] == "success"
        assert ids(copy, NAME) == upto(8)
        assert ids(root, NAME) == upto(5)

    def test_a_moved_project_continues(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry(NAME))
        assert run_sync(root, method, NAME, 5)["status"] == "success"
        moved = tmp_path / "moved"
        root.rename(moved)

        assert run_sync(moved, method, NAME, 8)["status"] == "success"
        assert ids(moved, NAME) == upto(8)

    def test_data_without_state_is_refused(self, tmp_path: Path, method: str) -> None:
        """B04 copy half: the warehouse came along but the state did not."""
        root = project(tmp_path, "p", entry(NAME))
        assert run_sync(root, method, NAME, 5)["status"] == "success"
        shutil.rmtree(root / ".dlt" / "pipelines" / NAME)

        refused = run_sync(root, method, NAME, 8)
        assert refused["status"] == "failed"
        assert refused["error_type"] == MISSING_STATE_ERROR_TYPE
        assert ids(root, NAME) == upto(5)
        assert not (root / ".dlt" / "pipelines" / NAME).exists()  # still refused next time

    def test_a_moved_1014_project_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        moved = tmp_path / "moved"
        root.rename(moved)

        refused = run_sync(moved, method, NAME, 8)
        assert refused["error_type"] == MISSING_STATE_ERROR_TYPE
        assert ids(moved, NAME) == upto(5)


@pytest.mark.parametrize("method", METHODS)
class TestNoStateNoRefusal:
    def test_a_replace_only_source_is_not_refused(self, tmp_path: Path, method: str) -> None:
        import dlt

        root = project(tmp_path, "p", entry(NAME))

        def replace_source(n: int) -> Any:
            @dlt.resource(name="events", write_disposition="replace")
            def rows() -> Any:
                yield from ({"id": i} for i in range(1, n + 1))

            @dlt.source(name=NAME)
            def src() -> Any:
                yield rows

            return src()

        from dango.ingestion.dlt_runner import DltPipelineRunner

        assert sync(DltPipelineRunner(root), method, NAME, replace_source(3))["status"] == "success"
        shutil.rmtree(root / ".dlt" / "pipelines" / NAME)
        result = sync(DltPipelineRunner(root), method, NAME, replace_source(4))
        assert result["status"] == "success"
        assert ids(root, NAME) == upto(4)

    def test_a_dataset_another_source_writes_does_not_count(
        self, tmp_path: Path, method: str
    ) -> None:
        if method != "native":
            pytest.skip("only dlt_native sources set a dataset name")
        root = project(
            tmp_path, "p", entry("one", dataset_name="raw_ev"), entry(NAME, dataset_name="raw_ev")
        )
        from dango.ingestion.dlt_runner import DltPipelineRunner

        first = sync(
            DltPipelineRunner(root),
            method,
            "one",
            named_source("one", 3),
            native={"dataset_name": "raw_ev"},
        )
        assert first["status"] == "success"
        result = sync(
            DltPipelineRunner(root),
            method,
            NAME,
            named_source(NAME, 2),
            native={"dataset_name": "raw_ev"},
        )
        assert result["status"] == "success", result.get("error")


class TestAdoption:
    def made_here(self, root: Path, name: str, home: Path) -> Path:
        folder = machine_pipelines_dir() / name
        folder.mkdir(parents=True)
        (folder / "state.json").write_text(
            json.dumps({"_local": {"initial_cwd": str(root)}}), encoding="utf-8"
        )
        return folder

    def test_only_this_projects_folders_are_copied(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry(NAME))
        other = project(tmp_path, "q", entry(NAME))
        self.made_here(root, "mine", tmp_path)
        self.made_here(other, "theirs", tmp_path)
        self.made_here(root, "mine_backup_20260101_120000", tmp_path)
        self.made_here(root, "mine.pre-restore-20260101-120000", tmp_path)

        assert adopt_machine_state(root) == ["mine"]
        assert sorted(p.name for p in (root / ".dlt" / "pipelines").iterdir()) == [
            ".gitignore",
            "mine",
        ]
        assert adopt_machine_state(root) == []  # once

    def test_a_failed_copy_leaves_no_project_folder(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry(NAME))
        self.made_here(root, "mine", tmp_path)
        with (
            patch("dango.ingestion.pipeline_home.shutil.copytree", side_effect=OSError("full")),
            pytest.raises(OSError, match="full"),
        ):
            adopt_machine_state(root)
        assert sorted(p.name for p in (root / ".dlt").iterdir()) == []
        assert adopt_machine_state(root) == ["mine"]

    @pytest.mark.parametrize("method", METHODS)
    def test_a_failed_copy_fails_the_sync_and_the_next_one_continues(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        with (
            patch("dango.ingestion.pipeline_home.shutil.copytree", side_effect=OSError("full")),
            pytest.raises(OSError),
        ):
            run_sync(root, method, NAME, 8)
        assert ids(root, NAME) == upto(5)
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        assert ids(root, NAME) == upto(8)

    def test_a_killed_copy_is_cleaned_up_and_done_again(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry(NAME))
        self.made_here(root, "mine", tmp_path)
        dead = root / ".dlt" / "pipelines.adopting-999999-deadbeef"
        (dead / "mine").mkdir(parents=True)
        with patch("dango.utils.process.pid_alive", return_value=False):
            assert adopt_machine_state(root) == ["mine"]
        assert not dead.exists()

    def test_another_process_adopting_first_wins(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry(NAME))
        self.made_here(root, "mine", tmp_path)
        real_rename = os.rename

        def first_elsewhere(src: Any, dst: Any) -> None:
            Path(dst).mkdir(parents=True)
            (Path(dst) / ".gitignore").write_text(GITIGNORE_TEXT)
            real_rename(src, dst)

        with patch("dango.ingestion.pipeline_home.os.rename", side_effect=first_elsewhere):
            assert adopt_machine_state(root) == []
        assert [p.name for p in (root / ".dlt").iterdir()] == ["pipelines"]

    def test_dlt_data_dir_turns_it_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = project(tmp_path, "p", entry(NAME))
        monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "server" / ".dlt"))
        assert adopt_machine_state(root) == []
        assert project_pipelines_dir(root) == tmp_path / "server" / ".dlt" / "pipelines"
        assert not (root / ".dlt").exists()


class TestOwnership:
    def test_a_folder_inside_the_project_is_its_own(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry(NAME))
        folder = root / ".dlt" / "pipelines" / NAME
        folder.mkdir(parents=True)
        assert owns_pipeline_dir(folder, root)

    def test_letter_case_of_the_project_path_does_not_matter(self, tmp_path: Path) -> None:
        root = project(tmp_path, "Proj", entry(NAME))
        folder = root / ".dlt" / "pipelines" / NAME
        folder.mkdir(parents=True)
        other_case = tmp_path / "proj"
        if not other_case.exists():
            pytest.skip("case-sensitive file system")
        assert owns_pipeline_dir(folder, other_case)

    def test_a_shared_folder_elsewhere_needs_proof(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry(NAME))
        folder = tmp_path / "shared" / "pipelines" / NAME
        folder.mkdir(parents=True)
        assert not owns_pipeline_dir(folder, root)
        (folder / "state.json").write_text(
            json.dumps({"_local": {"initial_cwd": str(root)}}), encoding="utf-8"
        )
        assert owns_pipeline_dir(folder, root)

    @pytest.mark.parametrize("method", METHODS)
    def test_full_refresh_never_deletes_another_projects_shared_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """With an operator's shared DLT_DATA_DIR (as 1.0.14 locally): R6b refused, not done."""
        shared = tmp_path / "shared"
        monkeypatch.setenv("DLT_DATA_DIR", str(shared))
        p1 = project(tmp_path, "a", entry(NAME))
        p2 = project(tmp_path, "b", entry(NAME))
        assert run_sync(p2, method, NAME, 5)["status"] == "success"
        before = state_bytes(shared / "pipelines" / NAME)

        refused = run_sync(p1, method, NAME, 3, full_refresh=True)
        assert refused["status"] == "failed"
        assert "not created in this project folder" in refused["error"]
        assert state_bytes(shared / "pipelines" / NAME) == before


def test_every_dlt_pipeline_dango_makes_names_its_folder() -> None:
    """A `dlt.pipeline()` without `pipelines_dir=` would fall back to the machine-wide folder."""
    import ast

    package = Path(__file__).resolve().parents[2] / "dango"
    calls = []
    for path in package.rglob("*.py"):
        if "dlt_sources" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            func = getattr(node, "func", None)
            if (
                isinstance(node, ast.Call)
                and isinstance(func, ast.Attribute)
                and func.attr in ("pipeline", "attach")
                and isinstance(func.value, ast.Name)
                and func.value.id == "dlt"
            ):
                keywords = {k.arg for k in node.keywords}
                calls.append((path.name, node.lineno, "pipelines_dir" in keywords))
    assert len(calls) >= 5, calls
    assert all(named for _, _, named in calls), calls
