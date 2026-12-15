"""tests/factories/home_folder_project.py

A throwaway HOME for the S3-7 tests (a Dango project made in the home folder shares dlt's
machine-wide `~/.dlt/pipelines`): the HOME itself, a byte snapshot of a folder tree, the real CLI,
another project's 1.0.14-style state in `~/.dlt/pipelines`, and a pipeline another dlt tool made
from the home folder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.cli.init import ProjectInitializer
from tests.factories.dlt_state_projects import entry, isolate_home, project, run_sync

NAME = "ev"
WAY_OUT = "folder of its own"


def make_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """`tmp_path/home` as HOME (telemetry off, no driver download, no dbt docs, wide output)."""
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
    """`dango <args>` through the real CLI in *cwd* (dbt docs not generated)."""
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
