"""tests/unit/test_stale_sync_state.py

V3-1: after an upgrade (state copied into ``<project>/.dlt/pipelines``), a downgrade to 1.0.14 syncs
from dlt's machine-wide folder again. On the way back the project folder is older than what the
warehouse holds: continuing from it loaded rows a second time. The warehouse decides which saved
position is current (`stale_state.check_saved_position()`): the machine-wide one is copied in, or
the sync is refused. Real dlt pipelines and a real DuckDB under a throwaway HOME, both sync methods;
1.0.14 is played by a sync with ``DLT_DATA_DIR`` set to the machine-wide folder (where 1.0.14 keeps
its state, from the project root, as 1.0.14 does).
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.factories.dlt_state_projects import (
    entry,
    failed_load,
    ids,
    isolate_home,
    project,
    run_sync,
)
from tests.factories.empty_guard_runs import METHODS
from tests.factories.stale_state_runs import (
    AFTER_DOWNGRADE,
    NAME,
    check,
    downgraded,
    kept_old_folders,
    legacy_sync,
    machine_folder,
    project_folder,
    upto,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


@pytest.mark.parametrize("method", METHODS)
class TestReupgradeAfterDowngrade:
    def test_continues_from_the_position_the_warehouse_last_loaded(
        self, tmp_path: Path, method: str
    ) -> None:
        """V3-1 repro: 1.0.15 continued from its own stale folder and loaded 9..10 again."""
        root = downgraded(tmp_path, method)
        machine_state = (machine_folder() / "state.json").read_bytes()

        result = run_sync(root, method, NAME, 12)

        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12])  # no 9, 10 twice
        assert (machine_folder() / "state.json").read_bytes() == machine_state  # never changed
        assert len(kept_old_folders(root)) == 1  # the stale folder is kept, not deleted
        assert run_sync(root, method, NAME, 14)["status"] == "success"
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12, 13, 14])
        assert len(kept_old_folders(root)) == 1  # once only

    def test_a_stale_folder_with_a_waiting_package_is_not_kept(
        self, tmp_path: Path, method: str
    ) -> None:
        """Versions of the two folders count up apart: a stale folder's newer version beside a
        waiting package (a failed load before the downgrade) must not win over the warehouse."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5)["status"] == "success"
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        failed_load(root, method, NAME, 9)  # package of 9 kept with its newer state
        assert legacy_sync(root, method, 10)["status"] == "success"

        assert run_sync(root, method, NAME, 12)["status"] == "success"
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12])

    def test_neither_position_is_refused_and_a_full_refresh_recovers(
        self, tmp_path: Path, method: str
    ) -> None:
        root = downgraded(tmp_path, method)
        older = tmp_path / "m10"
        shutil.copytree(machine_folder(), older)
        assert legacy_sync(root, method, 12)["status"] == "success"  # warehouse at 12
        shutil.rmtree(machine_folder())
        shutil.copytree(older, machine_folder())  # neither 8 (project) nor 10 is current
        expected = sorted(AFTER_DOWNGRADE + [11, 12])

        refused = run_sync(root, method, NAME, 14)
        assert refused["status"] == "failed"
        assert refused["error_type"] == "sync_state_stale"
        assert f"dango sync {NAME} --full-refresh" in refused["error"]
        assert ids(root, NAME) == expected
        assert kept_old_folders(root) == []  # nothing moved

        assert run_sync(root, method, NAME, 14, full_refresh=True)["status"] == "success"
        assert ids(root, NAME) == upto(14)
        assert run_sync(root, method, NAME, 16)["status"] == "success"
        assert ids(root, NAME) == upto(16)

    def test_a_downgrade_through_another_projects_folder_is_refused(
        self, tmp_path: Path, method: str
    ) -> None:
        """M1 (PR-938-r1): A09 plus a downgrade. 1.0.14 syncs this project through a machine-wide
        folder another project made; it cannot be copied in, but this project's folder is stale."""
        other = project(tmp_path, "q", entry(NAME))
        assert legacy_sync(other, method, 5)["status"] == "success"  # q makes the folder
        root = project(tmp_path, "p", entry(NAME))
        assert run_sync(root, method, NAME, 5)["status"] == "success"  # p on 1.0.15 from the start
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        assert legacy_sync(root, method, 10)["status"] == "success"  # downgrade: from q's 5
        assert ids(root, NAME) == AFTER_DOWNGRADE

        refused = run_sync(root, method, NAME, 12)
        assert refused["status"] == "failed"
        assert refused["error_type"] == "sync_state_stale"
        assert "cannot be used in its place" in refused["error"]
        assert ids(root, NAME) == AFTER_DOWNGRADE  # base and the first head loaded 9..10 again
        assert kept_old_folders(root) == []
        assert run_sync(root, method, NAME, 12, full_refresh=True)["status"] == "success"
        assert run_sync(root, method, NAME, 14)["status"] == "success"
        assert ids(root, NAME) == upto(14)

    def test_an_unreadable_warehouse_refuses_and_the_next_run_continues(
        self, tmp_path: Path, method: str
    ) -> None:
        from tests.unit.test_sync_state_adoption import warehouse_held

        root = downgraded(tmp_path, method)
        with warehouse_held(root):
            refused = run_sync(root, method, NAME, 12)
        assert refused["error_type"] == "sync_state_stale"
        assert "could not be read" in refused["error"]
        assert kept_old_folders(root) == []
        assert run_sync(root, method, NAME, 12)["status"] == "success"
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12])

    def test_a_full_refresh_is_never_refused(self, tmp_path: Path, method: str) -> None:
        root = downgraded(tmp_path, method)
        with patch("dango.ingestion.dlt_runner.check_saved_position", side_effect=AssertionError):
            assert run_sync(root, method, NAME, 12, full_refresh=True)["status"] == "success"
        assert ids(root, NAME) == upto(12)


@pytest.mark.parametrize("method", METHODS)
class TestNoChangeForOtherProjects:
    def test_an_upgraded_project_reads_no_warehouse_for_it(
        self, tmp_path: Path, method: str
    ) -> None:
        """The common case: two stat calls, no warehouse (the copy keeps its original's time)."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5)["status"] == "success"
        with patch("dango.ingestion.stale_state._warehouse", side_effect=AssertionError):
            assert run_sync(root, method, NAME, 8)["status"] == "success"  # adopts
            assert run_sync(root, method, NAME, 8)["status"] == "success"  # nothing new
            assert run_sync(root, method, NAME, 10)["status"] == "success"
        assert ids(root, NAME) == upto(10)

    def test_a_fresh_project_reads_no_warehouse_for_it(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry(NAME))
        with patch("dango.ingestion.stale_state._warehouse", side_effect=AssertionError):
            assert run_sync(root, method, NAME, 3)["status"] == "success"
            assert run_sync(root, method, NAME, 5)["status"] == "success"
        assert ids(root, NAME) == upto(5)

    def test_another_project_syncing_the_machine_folder_changes_nothing_here(
        self, tmp_path: Path, method: str
    ) -> None:
        """A09: 1.0.14 in another project uses the folder this one made; this one is current."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5)["status"] == "success"
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        other = project(tmp_path, "q", entry(NAME))
        assert legacy_sync(other, method, 20)["status"] == "success"  # 1.0.14 in q: 6..20

        assert run_sync(root, method, NAME, 10)["status"] == "success"
        assert ids(root, NAME) == upto(10)
        assert kept_old_folders(root) == []

    def test_a_server_layout_is_left_alone(self, tmp_path: Path, method: str) -> None:
        """DLT_DATA_DIR (the server's <project>/.dlt): one folder, nothing to compare."""
        root = project(tmp_path, "p", entry(NAME))
        os.environ["DLT_DATA_DIR"] = str(root / ".dlt")
        try:
            with patch("dango.ingestion.stale_state._warehouse", side_effect=AssertionError):
                assert run_sync(root, method, NAME, 5)["status"] == "success"
                assert run_sync(root, method, NAME, 7)["status"] == "success"
        finally:
            os.environ.pop("DLT_DATA_DIR", None)
        assert ids(root, NAME) == upto(7)

    def test_a_downgrade_with_dlt_data_dir_needs_nothing(self, tmp_path: Path, method: str) -> None:
        """The documented downgrade (1.0.14 with DLT_DATA_DIR=<project>/.dlt) stays exact."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5)["status"] == "success"
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        os.environ["DLT_DATA_DIR"] = str(root / ".dlt")
        try:
            assert run_sync(root, method, NAME, 10)["status"] == "success"
        finally:
            os.environ.pop("DLT_DATA_DIR", None)
        assert run_sync(root, method, NAME, 12)["status"] == "success"
        assert ids(root, NAME) == upto(12)
        assert kept_old_folders(root) == []


@pytest.mark.parametrize("method", METHODS)
class TestSharedState:
    def test_two_sources_sharing_a_pipeline_continue_from_the_warehouse(
        self, tmp_path: Path, method: str
    ) -> None:
        """One folder for both: the first sync replaces it, the second finds it done."""
        if method == "dlt":
            pytest.skip("the registry method names its pipeline after the source")
        shared = {"pipeline_name": "shp"}
        root = project(tmp_path, "p", entry("a", **shared), entry("b", **shared))

        def both(rows: int, legacy: bool) -> None:
            for name in ("a", "b"):
                if legacy:
                    done = legacy_sync(root, "native", rows, name=name, native=shared)
                else:
                    done = run_sync(root, "native", name, rows, native=shared)
                assert done["status"] == "success", done.get("error")

        both(5, legacy=True)
        both(8, legacy=False)
        both(10, legacy=True)  # 1.0.14 again: 6..10 from 5 (6..8 twice, its own behaviour)
        both(12, legacy=False)
        for name in ("a", "b"):
            assert ids(root, name) == sorted(AFTER_DOWNGRADE + [11, 12]), name
        assert len(list((root / ".dlt").glob("pipelines.replaced-*/old/shp"))) == 1

    def test_a_kept_package_newer_than_the_warehouse_is_still_loaded(
        self, tmp_path: Path, method: str
    ) -> None:
        """A failed 1.0.15 load (state kept with its package) stays the position when 1.0.14 only
        touched the machine-wide folder (a failed run puts its state file back)."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5)["status"] == "success"
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        failed_load(root, method, NAME, 10)
        os.utime(machine_folder() / "state.json")  # newer than the project's

        assert run_sync(root, method, NAME, 12)["status"] == "success"
        assert ids(root, NAME) == upto(12)
        assert kept_old_folders(root) == []

    def test_a_restore_after_a_downgrade_is_left_to_the_restore(
        self, tmp_path: Path, method: str
    ) -> None:
        """A restore sets the project folder aside; this check then has nothing to compare."""
        from tests.unit.test_sync_state_adoption import restore, warehouse_archive

        root = downgraded(tmp_path, method)
        archive = warehouse_archive(root, tmp_path)
        restored = restore(root, archive)
        assert restored.exit_code == 0, restored.output
        assert not project_folder(root).exists()
        with patch("dango.ingestion.stale_state._warehouse", side_effect=AssertionError):
            result = run_sync(root, method, NAME, 12)
        assert result["status"] == "success", result.get("error")
        assert kept_old_folders(root) == []


class TestDecisions:
    def test_a_source_that_needs_no_position_is_not_checked(self, tmp_path: Path) -> None:
        root = downgraded(tmp_path, "native")
        with patch("dango.ingestion.stale_state._warehouse", side_effect=AssertionError):
            assert check(root, safe=True).refusal is None
        assert kept_old_folders(root) == []

    def test_no_position_in_the_warehouse_keeps_the_project_folder(self, tmp_path: Path) -> None:
        from tests.factories.dlt_state_projects import drop_schema

        root = downgraded(tmp_path, "native")
        drop_schema(root, f"raw_{NAME}")
        result = check(root)
        assert result.refusal is None and result.note is None
        assert kept_old_folders(root) == []

    def test_the_project_folder_missing_is_left_to_the_missing_state_check(
        self, tmp_path: Path
    ) -> None:
        root = downgraded(tmp_path, "native")
        shutil.rmtree(project_folder(root))
        assert check(root) == type(check(root))()
        assert not project_folder(root).exists()

    def test_a_second_source_on_the_same_pipeline_finds_it_done(self, tmp_path: Path) -> None:
        root = downgraded(tmp_path, "native")
        first = check(root)
        assert first.note is not None and first.refusal is None
        with patch("dango.ingestion.stale_state._warehouse", side_effect=AssertionError):
            assert check(root) == type(first)()

    def test_another_process_replacing_first_wins(self, tmp_path: Path) -> None:
        root = downgraded(tmp_path, "native")
        real_rename = os.rename

        def first_elsewhere(src: Any, dst: Any) -> None:
            if Path(dst) == project_folder(root):  # the other sync put its copy in first
                shutil.copytree(machine_folder(), dst)
            real_rename(src, dst)

        with patch("dango.ingestion.stale_state.os.rename", side_effect=first_elsewhere):
            assert check(root).refusal is None
        assert json.loads((project_folder(root) / "state.json").read_text()) == json.loads(
            (machine_folder() / "state.json").read_text()
        )
        assert list((root / ".dlt").glob("pipelines.replacing-*")) == []
        assert run_sync(root, "native", NAME, 12)["status"] == "success"
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12])


# Each point of the replacement, by the call that comes next: (function, call number)
