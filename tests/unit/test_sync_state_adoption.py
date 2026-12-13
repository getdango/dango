"""tests/unit/test_sync_state_adoption.py

Which of dlt's machine-wide pipeline folders (where Dango 1.0.14 kept them) a project takes as its
own, and when a sync without a saved position is refused. A folder is copied only when it was
created in this project folder AND holds the position this warehouse last loaded; a stale one (an
upgrade, a downgrade, an earlier project at the same path) never comes back. Real dlt pipelines and
a real DuckDB under a throwaway HOME, both sync methods.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.ingestion.missing_state import _holds_data
from dango.ingestion.pipeline_home import (
    GITIGNORE_TEXT,
    MISSING_STATE_ERROR_TYPE,
    adopt_machine_state,
    machine_pipelines_dir,
    project_pipelines_dir,
)
from tests.factories.dlt_state_projects import entry, ids, isolate_home, project, run_sync
from tests.factories.empty_guard_runs import METHODS, sync

pytestmark = pytest.mark.unit

NAME = "ev"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def legacy_sync(root: Path, method: str, rows: int, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A sync that keeps its state where 1.0.14 kept it: dlt's machine-wide folder."""
    with monkeypatch.context() as m:
        m.setenv("DLT_DATA_DIR", str(machine_pipelines_dir().parent))
        return run_sync(root, method, NAME, rows)


def legacy_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: int = 5) -> Path:
    root = project(tmp_path, "p", entry(NAME))
    assert legacy_sync(root, "native", rows, monkeypatch)["status"] == "success"
    return root


def made_here(root: Path, name: str) -> Path:
    """A machine-wide folder created in *root* whose state this warehouse never loaded."""
    folder = machine_pipelines_dir() / name
    folder.mkdir(parents=True)
    (folder / "state.json").write_text(
        json.dumps({"_local": {"initial_cwd": str(root)}}), encoding="utf-8"
    )
    return folder


@contextmanager
def warehouse_held(root: Path) -> Iterator[None]:
    """Another process holds the warehouse open for writing (no other process can read it)."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import duckdb, sys, time; c = duckdb.connect(sys.argv[1]); print('ok', flush=True); "
            "time.sleep(120)",
            str(root / "data" / "warehouse.duckdb"),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ok"
        yield
    finally:
        holder.kill()
        holder.wait()


class TestWhichFoldersAreCopied:
    def test_only_this_projects_current_folders(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = legacy_project(tmp_path, monkeypatch)
        other = project(tmp_path, "q", entry(NAME))
        made_here(other, "theirs")
        made_here(root, "stale")  # made here, never loaded into this warehouse
        made_here(root, f"{NAME}_backup_20260101_120000")
        made_here(root, f"{NAME}.pre-restore-20260101-120000")

        assert adopt_machine_state(root) == [NAME]
        names = sorted(p.name for p in project_pipelines_dir(root).iterdir())
        assert names == [".gitignore", NAME]
        assert adopt_machine_state(root) == []  # the folder exists: nothing more

    def test_a_failed_copy_leaves_no_project_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = legacy_project(tmp_path, monkeypatch)
        with (
            patch("dango.ingestion.pipeline_home.shutil.copytree", side_effect=OSError("full")),
            pytest.raises(OSError, match="full"),
        ):
            adopt_machine_state(root)
        assert [p.name for p in (root / ".dlt").iterdir() if p.name.startswith("pipelines")] == []
        assert adopt_machine_state(root) == [NAME]

    def test_a_copy_that_differs_from_its_original_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = legacy_project(tmp_path, monkeypatch)
        import shutil

        real = shutil.copytree

        def changed_on_the_way(src: Any, dst: Any, *args: Any, **kw: Any) -> Any:
            out = real(src, dst, *args, **kw)
            if Path(dst).name == NAME:  # the pipeline folder, not one of its subfolders
                (Path(dst) / "state.json").write_text("{}", encoding="utf-8")
            return out

        with (
            patch("dango.ingestion.pipeline_home.shutil.copytree", side_effect=changed_on_the_way),
            pytest.raises(OSError, match="changed while it was copied"),
        ):
            adopt_machine_state(root)
        assert not project_pipelines_dir(root).exists()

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

    def test_an_unreadable_warehouse_copies_nothing_and_the_next_run_does(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = legacy_project(tmp_path, monkeypatch)
        with warehouse_held(root), pytest.raises(OSError, match="could not be read"):
            adopt_machine_state(root)
        assert not project_pipelines_dir(root).exists()  # the one-time step is not used up
        assert run_sync(root, "native", NAME, 8)["status"] == "success"
        assert ids(root, NAME) == upto(8)

    def test_a_warehouse_query_that_fails_copies_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Opened but not readable (a damaged state table): never taken as "nothing current"."""
        root = legacy_project(tmp_path, monkeypatch)
        with (
            patch(
                "dango.ingestion.pipeline_home._newest_position",
                side_effect=RuntimeError("bad table"),
            ),
            pytest.raises(OSError, match="could not be read"),
        ):
            adopt_machine_state(root)
        assert not project_pipelines_dir(root).exists()
        assert adopt_machine_state(root) == [NAME]

    def test_another_process_adopting_first_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = legacy_project(tmp_path, monkeypatch)
        real_rename = os.rename

        def first_elsewhere(src: Any, dst: Any) -> None:
            Path(dst).mkdir(parents=True)
            (Path(dst) / ".gitignore").write_text(GITIGNORE_TEXT)
            real_rename(src, dst)

        with patch("dango.ingestion.pipeline_home.os.rename", side_effect=first_elsewhere):
            assert adopt_machine_state(root) == []
        assert [p.name for p in (root / ".dlt").iterdir() if p.name.startswith("pipelines")] == [
            "pipelines"
        ]

    def test_dlt_data_dir_turns_it_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = project(tmp_path, "p", entry(NAME))
        monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "server" / ".dlt"))
        assert adopt_machine_state(root) == []
        assert project_pipelines_dir(root) == tmp_path / "server" / ".dlt" / "pipelines"
        assert not (root / ".dlt").exists()


class TestKilledCopies:
    def dead_copy(self, root: Path, pid: int) -> Path:
        dead = root / ".dlt" / f"pipelines.adopting-{pid}-deadbeef"
        (dead / NAME).mkdir(parents=True)
        return dead

    def test_a_killed_copy_is_removed_and_done_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = legacy_project(tmp_path, monkeypatch)
        dead = self.dead_copy(root, 999999)
        with patch("dango.utils.process.pid_alive", return_value=False):
            assert adopt_machine_state(root) == [NAME]
        assert not dead.exists()

    def test_one_left_beside_a_finished_folder_is_removed_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: killed while another run finished the adoption."""
        root = legacy_project(tmp_path, monkeypatch)
        assert adopt_machine_state(root) == [NAME]
        dead = self.dead_copy(root, 999999)
        with patch("dango.utils.process.pid_alive", return_value=False):
            assert adopt_machine_state(root) == []
        assert not dead.exists()

    def test_a_running_processs_copy_is_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = legacy_project(tmp_path, monkeypatch)
        busy = self.dead_copy(root, 999999)
        with patch("dango.utils.process.pid_alive", return_value=True):
            assert adopt_machine_state(root) == [NAME]
        assert busy.is_dir()


@pytest.mark.parametrize("method", METHODS)
class TestStaleFoldersNeverComeBack:
    def test_deleting_an_upgraded_projects_folder_is_refused_not_continued(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """H1a: the 1.0.14 copy is stale once 1.0.15 has synced; it must not be taken again."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 8, monkeypatch)["status"] == "success"
        assert run_sync(root, method, NAME, 12)["status"] == "success"
        import shutil

        shutil.rmtree(root / ".dlt" / "pipelines")

        refused = run_sync(root, method, NAME, 14)
        assert refused["status"] == "failed"
        assert refused["error_type"] == MISSING_STATE_ERROR_TYPE
        assert str(machine_pipelines_dir() / NAME) not in refused["error"]  # M1: stale, no hint
        assert ids(root, NAME) == upto(12)  # nothing loaded twice

    def test_a_project_made_again_at_the_same_path_loads_its_whole_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """H1b: an old project's position must not skip rows in a new, empty warehouse."""
        old = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(old, method, 8, monkeypatch)["status"] == "success"
        old.rename(tmp_path / "p-old")
        new = project(tmp_path, "p", entry(NAME))

        assert run_sync(new, method, NAME, 10)["status"] == "success"
        assert ids(new, NAME) == upto(10)

    def test_the_hint_is_given_only_for_this_warehouses_position_and_works(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """M1: a moved 1.0.14 project: the machine folder is the warehouse's last position."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        moved = tmp_path / "moved"
        root.rename(moved)
        machine = machine_pipelines_dir() / NAME

        refused = run_sync(moved, method, NAME, 8)
        assert refused["error_type"] == MISSING_STATE_ERROR_TYPE
        assert str(machine) in refused["error"]
        import shutil

        shutil.copytree(machine, moved / ".dlt" / "pipelines" / NAME)
        assert run_sync(moved, method, NAME, 8)["status"] == "success"
        assert ids(moved, NAME) == upto(8)

    def test_a_restore_before_the_first_upgraded_sync_misses_no_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """R8: restore's begin() takes the current position in first, then sets it aside."""
        from dango.cli.commands.local_backup import backup_group

        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5, monkeypatch)["status"] == "success"
        content = tmp_path / "backup-20260101-000000"
        (content / "data").mkdir(parents=True)
        (content / "data" / "warehouse.duckdb").write_bytes(
            (root / "data" / "warehouse.duckdb").read_bytes()
        )
        archive = tmp_path / "backup-20260101-000000.tar.gz"
        with tarfile.open(archive, mode="w:gz") as tf:
            tf.add(str(content), arcname=content.name)
        assert legacy_sync(root, method, 8, monkeypatch)["status"] == "success"
        machine_state = (machine_pipelines_dir() / NAME / "state.json").read_bytes()

        with patch("dango.cli.commands.local_backup.require_project_context", return_value=root):
            restored = CliRunner().invoke(
                backup_group, ["restore", str(archive), "--yes"], obj={"project_root": root}
            )
        assert restored.exit_code == 0, restored.output
        assert ids(root, NAME) == upto(5)

        assert run_sync(root, method, NAME, 10)["status"] == "success"
        rows = ids(root, NAME)
        assert isinstance(rows, list) and sorted(set(rows)) == upto(10)  # 6..8 not missing
        assert (machine_pipelines_dir() / NAME / "state.json").read_bytes() == machine_state


@pytest.mark.parametrize("method", METHODS)
class TestWhenNoPositionIsNeeded:
    def test_a_source_that_merges_on_a_key_is_not_refused(
        self, tmp_path: Path, method: str
    ) -> None:
        """L3: loading its history again updates the same rows."""
        import dlt

        from dango.ingestion.dlt_runner import DltPipelineRunner

        root = project(tmp_path, "p", entry(NAME))

        def merge_source(n: int) -> Any:
            @dlt.resource(name="events", write_disposition="merge", primary_key="id")
            def rows(cursor: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
                yield from ({"id": i} for i in range(1, n + 1) if i > cursor.last_value)

            @dlt.source(name=NAME)
            def src() -> Any:
                yield rows

            return src()

        assert sync(DltPipelineRunner(root), method, NAME, merge_source(3))["status"] == "success"
        import shutil

        shutil.rmtree(root / ".dlt" / "pipelines" / NAME)
        result = sync(DltPipelineRunner(root), method, NAME, merge_source(4))
        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == upto(4)

    def test_an_unreadable_warehouse_refuses(self, tmp_path: Path, method: str) -> None:
        """R10: a warehouse that cannot be read is never taken as empty."""
        root = project(tmp_path, "p", entry(NAME))
        assert run_sync(root, method, NAME, 5)["status"] == "success"
        import shutil

        shutil.rmtree(root / ".dlt" / "pipelines" / NAME)
        with warehouse_held(root):
            assert (
                _holds_data(root / "data" / "warehouse.duckdb", [f"raw_{NAME}"], NAME, False)
                is None
            )
            refused = run_sync(root, method, NAME, 8)
        assert refused["status"] == "failed"
        assert refused["error_type"] == MISSING_STATE_ERROR_TYPE
        assert "could not be read" in refused["error"]
        assert ids(root, NAME) == upto(5)
