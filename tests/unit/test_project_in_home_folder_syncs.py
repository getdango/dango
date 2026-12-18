"""tests/unit/test_project_in_home_folder_syncs.py

S3-7, round 2: a project made in the home folder syncs nothing. Its `.dlt/pipelines` is dlt's
machine-wide `~/.dlt/pipelines`, so a plain sync would continue from (and rewrite) another
pipeline's saved position of the same name: rows silently missing (the other project's cursor) or
a re-added source loading 0 rows (its own kept state). Every sync, plain or full refresh, every
source type and every entry point (CLI, scheduler/web runner, MCP) is refused before any dlt step,
with one message (`error_type` `project_in_shared_dlt_folder`) naming the way out. Normal projects
and the server layout sync as before, and so does a project in root's own home folder run as root
(dlt keeps root's state in /var/dlt).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from dango.ingestion.pipeline_home import owns_pipeline_dir
from dango.ingestion.shared_dlt_folder import (
    MOVE_PROJECT_TEXT,
    SHARED_DLT_FOLDER_ERROR_TYPE,
    shared_folder_sync_refusal,
    unsafe_project_folder,
)
from dango.ingestion.sources.setup_lifecycle import remove_source
from tests.factories.dlt_state_projects import (
    drop_schema,
    entry,
    ids,
    project,
    run_sync,
    write_sources,
)
from tests.factories.empty_guard_runs import METHODS
from tests.factories.home_folder_project import (
    NAME,
    WAY_OUT,
    cli,
    make_home,
    other_projects_state,
    tree,
)

pytestmark = pytest.mark.unit

GUARD = "dango.ingestion.dlt_runner.shared_folder_sync_refusal"


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    return make_home(monkeypatch, tmp_path)


def state(home: Path, name: str) -> bytes:
    return (home / ".dlt" / "pipelines" / name / "state.json").read_bytes()


def assert_refused(result: dict, home: Path) -> None:
    assert result["status"] == "failed", result
    assert result.get("error_type") == SHARED_DLT_FOLDER_ERROR_TYPE
    assert WAY_OUT in result["error"] and str(home) in result["error"]


def files_source(home: Path) -> dict:
    inputs = home / "inputs"
    inputs.mkdir(exist_ok=True)
    (inputs / "a.csv").write_text("id,item\n1,a\n", encoding="utf-8")
    return {
        "name": "files",
        "type": "local_files",
        "local_files": {"directory": str(inputs), "file_pattern": "*.csv"},
    }


@pytest.mark.parametrize("method", METHODS)
class TestEverySyncIsRefused:
    def test_remove_then_re_add_does_not_load_zero_rows(self, home: Path, method: str) -> None:
        """R1: the kept state of a removed source made its re-add sync load 0 rows."""
        write_sources(home, entry("solo"))
        with patch(GUARD, return_value=None, create=True):  # synced by an earlier version
            assert run_sync(home, method, "solo", 5)["status"] == "success"
        drop_schema(home, "raw_solo")
        remove_source(home, "solo", force=True)
        kept = state(home, "solo")
        write_sources(home, entry("solo"))

        result = run_sync(home, method, "solo", 5)

        assert_refused(result, home)
        assert result.get("rows_loaded", 0) == 0
        assert state(home, "solo") == kept  # nothing changed or deleted

    def test_another_projects_cursor_is_never_continued(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """A same-named pipeline of another project: base gave [4, 5] (1-3 silently missing)."""
        other, kept = other_projects_state(tmp_path, home, monkeypatch, method)
        write_sources(home, entry(NAME))

        result = run_sync(home, method, NAME, 5)

        assert_refused(result, home)
        assert ids(home, NAME) == "<no warehouse>"
        assert state(home, NAME) == kept
        with monkeypatch.context() as m:  # the other project continues exactly
            m.setenv("DLT_DATA_DIR", str(home / ".dlt"))
            assert run_sync(other, method, NAME, 8)["status"] == "success"
        assert ids(other, NAME) == list(range(1, 9))

    def test_full_refresh_is_refused_the_same_way(self, home: Path, method: str) -> None:
        write_sources(home, entry(NAME))
        assert_refused(run_sync(home, method, NAME, 3, full_refresh=True), home)


@pytest.fixture(scope="module")
def fresh(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.factories.scaffold_project import build_fresh_project

    return build_fresh_project(tmp_path_factory)


def home_project(home: Path, fresh: Path, *entries: dict) -> Path:
    """A real `dango init` project in HOME (as an earlier version made it), with *entries*."""
    shutil.copytree(fresh, home, dirs_exist_ok=True)
    (home / ".dango" / "sources.yml").write_text(
        yaml.safe_dump({"version": "1.0", "sources": list(entries)}), encoding="utf-8"
    )
    return home


def no_rows_of_files(home: Path) -> bool:
    return ids(home, "files", table="files") in ("<no warehouse>", "<CatalogException>")


class TestEveryEntryPoint:
    def test_cli_sync(self, home: Path, fresh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home_project(home, fresh, entry(NAME), files_source(home))
        before = tree(home / ".dlt")

        result = cli(home, monkeypatch, "sync", "--yes")

        assert result.exit_code != 0
        out = result.output.replace("\n", "")
        assert "Dango does not sync a project here" in out and WAY_OUT in out
        assert no_rows_of_files(home)
        assert tree(home / ".dlt") == before

    def test_scheduler_and_web_runner(self, home: Path, fresh: Path) -> None:
        from dango.platform.scheduling.sync_trigger import run_manual_sync

        home_project(home, fresh, files_source(home))
        result = run_manual_sync(
            home, ["files"], write_progress=True, sync_id="s37", skip_dbt=True, source_label="t"
        )
        assert "Dango does not sync a project here" in json.dumps(result, default=str)
        assert no_rows_of_files(home)

    def test_mcp_run_sync(self, home: Path, fresh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from dango.cli.commands import mcp_operations

        home_project(home, fresh, files_source(home))
        monkeypatch.setenv("DANGO_PROJECT_ROOT", str(home))
        monkeypatch.chdir(home)
        with patch(
            "dango.visualization.metabase.refresh_metabase_connection",
            return_value=(False, "x", None),
        ):
            result = mcp_operations.run_sync("files")
        assert result["status"] == "failed", result
        assert "Dango does not sync a project here" in json.dumps(result, default=str)
        assert no_rows_of_files(home)


class TestOtherProjectsStillSync:
    def test_a_normal_project(self, home: Path, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry(NAME))
        assert shared_folder_sync_refusal(root) is None
        assert run_sync(root, "native", NAME, 3)["status"] == "success"
        assert run_sync(root, "native", NAME, 5)["status"] == "success"
        assert ids(root, NAME) == [1, 2, 3, 4, 5]

    def test_a_project_in_a_subfolder_of_home(self, home: Path) -> None:
        root = home / "my-dango"
        write_sources(root, entry(NAME))
        assert run_sync(root, "dlt", NAME, 4)["status"] == "success"
        assert ids(root, NAME) == [1, 2, 3, 4]

    def test_the_server_layout(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = project(tmp_path, "srv", entry(NAME))
        monkeypatch.setenv("DLT_DATA_DIR", str(root / ".dlt"))
        assert shared_folder_sync_refusal(root) is None
        assert run_sync(root, "dlt", NAME, 3)["status"] == "success"
        assert run_sync(root, "dlt", NAME, 5)["status"] == "success"
        assert ids(root, NAME) == [1, 2, 3, 4, 5]


class TestTheWayOut:
    def test_it_never_says_to_move_dot_dango(self, home: Path) -> None:
        """`~/.dango` also holds the cloud token, SSH key and every project's Metabase secrets."""
        for text in (MOVE_PROJECT_TEXT, shared_folder_sync_refusal(home) or ""):
            assert "move its .dango" not in text and "move its .dango" not in text.lower()
            assert "copy only" in text and "leave the rest" in text
            for own in (".dango/project.yml", ".dango/sources.yml", "custom_sources/", ".env"):
                assert own in text, own

    def test_init_in_home_names_no_dot_dango_move(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_sources(home, entry(NAME))  # an existing project there: the move is named
        result = cli(home, monkeypatch, "init", ".", "--force")
        out = result.output.replace("\n", "")
        assert result.exit_code != 0 and "copy only" in out
        assert "move its .dango" not in out

    def test_dlts_own_data_folder_counts_for_init(
        self, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """X1: dlt picks `$XDG_DATA_HOME/dlt` when `~/.dlt` does not exist."""
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
        assert not (home / ".dlt").exists()
        reason = unsafe_project_folder(xdg)
        assert reason is not None and str(xdg / "dlt") in reason


@pytest.fixture
def as_root(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], None]:
    """Run as root (euid 0) with *root_home* as uid 0's own home folder (its passwd entry)."""

    def become(root_home: Path) -> None:
        monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
        monkeypatch.setattr("pwd.getpwuid", lambda uid: SimpleNamespace(pw_dir=str(root_home)))

    return become


@pytest.mark.skipif(sys.platform == "win32", reason="no root user (euid 0) on Windows")
class TestRunAsRoot:
    """r2 S1: as root dlt keeps its state in /var/dlt (`global_dir()`), never root's own ~/.dlt."""

    def test_a_project_in_roots_own_home_syncs(
        self, home: Path, as_root: Callable[[Path], None]
    ) -> None:
        as_root(home)  # HOME is root's own home (/root)
        write_sources(home, entry(NAME))
        assert shared_folder_sync_refusal(home) is None
        assert unsafe_project_folder(home) is None  # init there too
        assert run_sync(home, "native", NAME, 3)["status"] == "success"
        assert run_sync(home, "dlt", NAME, 5)["status"] == "success"
        assert ids(home, NAME) == [1, 2, 3, 4, 5]
        folder = home / ".dlt" / "pipelines" / NAME
        assert owns_pipeline_dir(folder, home)

    def test_another_users_home_kept_under_sudo_is_still_refused(
        self, home: Path, tmp_path: Path, as_root: Callable[[Path], None]
    ) -> None:
        """`sudo` with HOME=/home/x: that user's own dlt tools use /home/x/.dlt."""
        as_root(tmp_path / "root")
        write_sources(home, entry(NAME))
        assert_refused(run_sync(home, "native", NAME, 3), home)
        assert unsafe_project_folder(home) is not None

    def test_the_folder_root_dlt_really_uses_is_still_refused(
        self, home: Path, as_root: Callable[[Path], None]
    ) -> None:
        as_root(home)
        from dlt.common.runtime.run_context import global_dir

        var_dlt = Path(global_dir())
        assert var_dlt == Path("/var/dlt")  # dlt's own choice for euid 0
        reason = unsafe_project_folder(var_dlt.parent)
        assert reason is not None and str(var_dlt) in reason
        assert unsafe_project_folder(var_dlt) is not None

    def test_not_root_the_home_project_is_still_refused(self, home: Path) -> None:
        write_sources(home, entry(NAME))
        assert_refused(run_sync(home, "native", NAME, 3), home)
