"""tests/unit/test_project_in_home_folder.py

A project in the home folder (S3-7): its `.dlt/pipelines` IS dlt's machine-wide `~/.dlt/pipelines`,
which other dlt tools and other (1.0.14) projects use. `dango init` refuses such a folder (also `/`,
a folder holding `~/.dlt` or `DLT_DATA_DIR`, or inside one), and a project already made there never
deletes, moves or rewrites a folder in it: `dango source remove`, `dango db clean`, a full refresh and
a local restore refuse with the way out. Real folders, real dlt pipelines, the real CLI, under a
throwaway HOME. The server layout (`DLT_DATA_DIR=<project>/.dlt`) is unchanged.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.cli.init import ProjectInitializer
from dango.ingestion.pipeline_home import owns_pipeline_dir
from dango.ingestion.shared_dlt_folder import shared_machine_folder, unsafe_project_folder
from dango.ingestion.sources.setup_lifecycle import remove_source
from tests.factories.dlt_state_projects import (
    db_clean,
    entry,
    ids,
    isolate_home,
    plant_orphan_state,
    project,
    run_sync,
    write_sources,
)
from tests.factories.empty_guard_runs import METHODS

pytestmark = pytest.mark.unit

NAME = "ev"
WAY_OUT = "folder of its own"


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "home"
    isolate_home(monkeypatch, path)
    monkeypatch.setattr("dango.utils.driver.reuse_verified_driver", lambda plugins_dir: True)
    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", lambda self: True)
    monkeypatch.setenv("COLUMNS", "400")
    return path


def tree(root: Path) -> dict[str, bytes | None]:
    """Every path below *root*, but the log every command writes in a project (`.dango/logs`)."""
    return {
        rel: None if p.is_dir() else p.read_bytes()
        for p in sorted(root.rglob("*"))
        if not (rel := p.relative_to(root).as_posix()).startswith(".dango/logs")
    }


def cli(cwd: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> Any:
    from dango.cli.main import cli as main

    monkeypatch.chdir(cwd)
    with patch(
        "dango.transformation.docs_locked.generate_dbt_docs_locked", return_value=(True, "")
    ):
        return CliRunner().invoke(main, list(args), catch_exceptions=True)


def other_projects_state(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, method: str = "native"
) -> tuple[Path, bytes]:
    """Another project synced as 1.0.14 did: its state in dlt's machine-wide `~/.dlt/pipelines`."""
    other = project(tmp_path, "other", entry(NAME))
    with monkeypatch.context() as m:
        m.setenv("DLT_DATA_DIR", str(home / ".dlt"))
        assert run_sync(other, method, NAME, 5)["status"] == "success"
    folder = home / ".dlt" / "pipelines" / NAME
    return other, (folder / "state.json").read_bytes()


def tool_folder(home: Path, name: str = "tool_x") -> Path:
    """A pipeline another dlt tool made, run from the home folder (dlt records cwd = HOME)."""
    folder = home / ".dlt" / "pipelines" / name
    folder.mkdir(parents=True)
    (folder / "state.json").write_text(
        json.dumps({"_local": {"initial_cwd": str(home)}, "_state_version": 3}), encoding="utf-8"
    )
    return folder


# --- `dango init` -------------------------------------------------------------------------------


class TestInitRefusesTheHomeFolder:
    @pytest.mark.parametrize("spelling", [".", "home", "home/", "home/../home", "link"])
    def test_refused_however_the_folder_is_named(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
    ) -> None:
        (tmp_path / "link").symlink_to(home, target_is_directory=True)
        before = tree(home)
        cwd = home if spelling == "." else tmp_path
        result = cli(cwd, monkeypatch, "init", spelling, "--skip-wizard")
        assert result.exit_code != 0
        assert "home folder" in result.output and WAY_OUT in result.output
        assert "Nothing was changed" in result.output
        assert tree(home) == before

    def test_refused_when_home_is_a_link(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HOME names a link (macOS /var -> /private/var); the project path is the real folder."""
        link = tmp_path / "home-link"
        link.symlink_to(home, target_is_directory=True)
        monkeypatch.setenv("HOME", str(link) + "/")
        monkeypatch.setenv("USERPROFILE", str(link) + "/")
        before = tree(home)
        result = cli(home.resolve(), monkeypatch, "init", ".", "--skip-wizard")
        assert result.exit_code != 0 and WAY_OUT in result.output
        assert tree(home) == before

    def test_refused_in_another_letter_case(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other_case = tmp_path / "HOME"
        if not other_case.exists():
            pytest.skip("case-sensitive file system")
        before = tree(home)
        result = cli(tmp_path, monkeypatch, "init", "HOME", "--skip-wizard")
        assert result.exit_code != 0 and WAY_OUT in result.output
        assert tree(home) == before

    def test_force_is_refused_too(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        write_sources(home, entry(NAME))  # a project made there by an earlier version
        before = tree(home)
        result = cli(home, monkeypatch, "init", ".", "--force")
        assert result.exit_code != 0 and WAY_OUT in result.output
        assert tree(home) == before

    def test_a_folder_holding_home_is_refused(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = tree(tmp_path)
        result = cli(tmp_path, monkeypatch, "init", ".", "--skip-wizard")
        assert result.exit_code != 0
        assert str(home / ".dlt") in result.output.replace("\n", "")
        assert tree(tmp_path) == before

    def test_a_folder_inside_dlts_folder_is_refused(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (home / ".dlt").mkdir()
        result = cli(home, monkeypatch, "init", ".dlt/proj", "--skip-wizard")
        assert result.exit_code != 0
        assert not (home / ".dlt" / "proj").exists()

    def test_a_folder_holding_dlt_data_dir_is_refused(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops = tmp_path / "ops"
        monkeypatch.setenv("DLT_DATA_DIR", str(ops / "shared-dlt"))
        result = cli(tmp_path, monkeypatch, "init", "ops", "--skip-wizard")
        assert result.exit_code != 0
        assert "DLT_DATA_DIR" in result.output
        assert not (ops / ".dango").exists()

    def test_the_top_of_the_file_system_is_refused(self, home: Path) -> None:
        """Checked without running init there: nothing may be written to `/` by a test."""
        top = Path(Path.cwd().anchor)
        reason = unsafe_project_folder(top)
        assert reason is not None and "top of the file system" in reason

    def test_a_subfolder_of_home_is_fine(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        result = cli(home, monkeypatch, "init", "my-dango", "--skip-wizard")
        assert result.exit_code == 0, result.output
        assert (home / "my-dango" / ".dango" / "project.yml").is_file()
        assert unsafe_project_folder(home / "my-dango") is None

    def test_the_server_layout_is_fine(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The server sets DLT_DATA_DIR=<project>/.dlt: the project's own folder, not a shared one."""
        root = tmp_path / "srv" / "project"
        monkeypatch.setenv("DLT_DATA_DIR", str(root / ".dlt"))
        assert unsafe_project_folder(root) is None
        result = cli(tmp_path, monkeypatch, "init", "srv/project", "--skip-wizard")
        assert result.exit_code == 0, result.output


# --- a project already made in the home folder ---------------------------------------------------


class TestAnExistingProjectInTheHomeFolder:
    def test_it_owns_no_folder_there(self, home: Path) -> None:
        write_sources(home, entry(NAME))
        folder = tool_folder(home)
        assert shared_machine_folder(home) is not None
        assert not owns_pipeline_dir(folder, home)  # dlt says it was made in HOME: not proof

    def test_found_before_dot_dlt_exists_in_another_letter_case(
        self, home: Path, tmp_path: Path
    ) -> None:
        """No `~/.dlt` yet and the project path spelt in another case: still dlt's folder."""
        write_sources(home, entry(NAME))
        other_case = tmp_path / "HOME"
        if not other_case.exists():
            pytest.skip("case-sensitive file system")
        assert not (home / ".dlt").exists()
        assert shared_machine_folder(other_case) is not None

    def test_source_remove_keeps_other_projects_and_tools_state(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other, kept = other_projects_state(tmp_path, home, monkeypatch)
        write_sources(home, entry(NAME))

        result = cli(home, monkeypatch, "source", "remove", NAME, "--yes")

        assert result.exit_code == 0, result.output
        assert "Kept the local sync state" in result.output and WAY_OUT in result.output
        assert (home / ".dlt" / "pipelines" / NAME / "state.json").read_bytes() == kept
        with monkeypatch.context() as m:  # the other project still continues from it
            m.setenv("DLT_DATA_DIR", str(home / ".dlt"))
            assert run_sync(other, "native", NAME, 8)["status"] == "success"
        assert ids(other, NAME) == list(range(1, 9))

    def test_db_clean_keeps_them(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, kept = other_projects_state(tmp_path, home, monkeypatch)
        tool = tool_folder(home)
        write_sources(home)
        (home / "data").mkdir()
        plant_orphan_state(home, f"raw_{NAME}", NAME)
        plant_orphan_state(home, "raw_tool_x", "tool_x")

        result = db_clean(home, monkeypatch)

        assert result.exit_code == 0, result.output
        assert "Local sync state that will also be removed" not in result.output
        assert WAY_OUT in result.output
        assert (home / ".dlt" / "pipelines" / NAME / "state.json").read_bytes() == kept
        assert (tool / "state.json").is_file()

    @pytest.mark.parametrize("method", METHODS)
    def test_full_refresh_is_refused(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        _, kept = other_projects_state(tmp_path, home, monkeypatch, method)
        write_sources(home, entry(NAME))

        result = run_sync(home, method, NAME, 3, full_refresh=True)

        assert result["status"] == "failed"
        assert WAY_OUT in result["error"] and str(home) in result["error"]
        assert (home / ".dlt" / "pipelines" / NAME / "state.json").read_bytes() == kept
        assert not (home / ".dlt" / "pipelines" / f"{NAME}_fullrefresh_staging").exists()

    def test_restore_is_refused_before_anything_changes(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tool = tool_folder(home, NAME)
        write_sources(home, entry(NAME))
        (home / "data").mkdir()
        (home / "data" / "warehouse.duckdb").write_bytes(b"")
        backups = home / ".dango" / "backups"
        backups.mkdir(parents=True)
        import tarfile

        archive = backups / "b.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(home / "data" / "warehouse.duckdb", arcname="p/data/warehouse.duckdb")
        before = tree(home)

        result = cli(home, monkeypatch, "backup", "restore", str(archive), "--yes")

        assert result.exit_code != 0
        assert WAY_OUT in result.output
        assert tree(home) == before
        assert (tool / "state.json").is_file()

    def test_a_pipelines_link_into_the_machine_wide_folder_counts_too(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, kept = other_projects_state(tmp_path, home, monkeypatch)
        root = project(tmp_path, "p", entry(NAME))
        (root / ".dlt").mkdir()
        (root / ".dlt" / "pipelines").symlink_to(
            home / ".dlt" / "pipelines", target_is_directory=True
        )
        assert shared_machine_folder(root) is not None

        remove_source(root, NAME, force=True)

        assert (home / ".dlt" / "pipelines" / NAME / "state.json").read_bytes() == kept


# --- what stays as it was ------------------------------------------------------------------------


class TestOtherLayoutsUnchanged:
    def test_a_normal_project_still_clears_its_own_state(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Positive control: the same remove in a project folder deletes its own folder only."""
        _, kept = other_projects_state(tmp_path, home, monkeypatch)
        root = project(tmp_path, "p", entry(NAME))
        assert run_sync(root, "native", NAME, 3)["status"] == "success"
        from tests.factories.dlt_state_projects import drop_schema

        drop_schema(root, f"raw_{NAME}")

        result = cli(root, monkeypatch, "source", "remove", NAME, "--yes")

        assert result.exit_code == 0, result.output
        assert "Cleared the local sync state" in result.output
        assert not (root / ".dlt" / "pipelines" / NAME).exists()
        assert (home / ".dlt" / "pipelines" / NAME / "state.json").read_bytes() == kept

    def test_the_server_layout_owns_its_folders(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = project(tmp_path, "srv", entry(NAME))
        monkeypatch.setenv("DLT_DATA_DIR", str(root / ".dlt"))
        assert shared_machine_folder(root) is None
        assert run_sync(root, "native", NAME, 3)["status"] == "success"
        folder = root / ".dlt" / "pipelines" / NAME
        assert owns_pipeline_dir(folder, root)
        assert run_sync(root, "native", NAME, 4, full_refresh=True)["status"] == "success"
        assert ids(root, NAME) == [1, 2, 3, 4]

    def test_a_shared_dlt_data_dir_inside_a_project_needs_proof(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only `<project>/.dlt/pipelines` is proof by place; another folder inside needs dlt's record."""
        root = project(tmp_path, "p", entry(NAME))
        shared = root / "ops-dlt" / "pipelines"
        foreign = shared / "foreign"
        foreign.mkdir(parents=True)
        (foreign / "state.json").write_text(
            json.dumps({"_local": {"initial_cwd": str(tmp_path)}}), encoding="utf-8"
        )
        mine = shared / "mine"
        mine.mkdir()
        (mine / "state.json").write_text(
            json.dumps({"_local": {"initial_cwd": str(root)}}), encoding="utf-8"
        )
        assert not owns_pipeline_dir(foreign, root)
        assert owns_pipeline_dir(mine, root)

    def test_a_pipelines_link_to_a_shared_folder_is_not_proof_by_place(
        self, home: Path, tmp_path: Path
    ) -> None:
        """`<project>/.dlt/pipelines` linked to another (shared) folder: dlt's record decides."""
        shared = tmp_path / "shared" / "pipelines"
        foreign = shared / "foreign"
        foreign.mkdir(parents=True)
        root = project(tmp_path, "p", entry(NAME))
        (root / ".dlt").mkdir()
        (root / ".dlt" / "pipelines").symlink_to(shared, target_is_directory=True)
        assert not owns_pipeline_dir(root / ".dlt" / "pipelines" / "foreign", root)

    def test_userprofile_is_a_home_folder_too(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Windows: dlt and Python take the home folder from %USERPROFILE%."""
        profile = tmp_path / "profile"
        profile.mkdir()
        monkeypatch.setenv("USERPROFILE", str(profile))
        reason = unsafe_project_folder(profile)
        assert reason is not None and "home folder" in reason
        assert os.path.isdir(home)
