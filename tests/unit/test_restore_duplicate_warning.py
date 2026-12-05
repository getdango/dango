"""tests/unit/test_restore_duplicate_warning.py

Every restore that brings back a warehouse says the next sync may load duplicate rows; other restores do not.
"""

from __future__ import annotations

import re
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.platform.cloud import backup
from tests.factories.backup_shell import ShellSSH, make_duckdb, run_spaces_restore

pytestmark = pytest.mark.unit

_WARNING = ("(duplicates)", "SELECT <key>, COUNT(*)", "--full-refresh", "is lost")


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;]*m", "", text))


def _content(tmp_path: Path, files: list[str]) -> Path:
    """Directory ``backup-1/`` holding *files* and a manifest."""
    top = tmp_path / "content" / "backup-1"
    top.mkdir(parents=True)
    for rel in [*files, "manifest.json"]:
        (top / rel).parent.mkdir(parents=True, exist_ok=True)
        if rel.endswith(".duckdb"):
            make_duckdb(top / rel, "archive")
        else:
            (top / rel).write_text("{}", encoding="utf-8")
    return top


def _archive(tmp_path: Path, files: list[str]) -> Path:
    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(str(_content(tmp_path, files)), arcname="backup-1")
    return archive


# --- dango backup restore -----------------------------------------------------------------------


def _local_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: list[str], project: Path
) -> Any:
    from dango.cli.commands.local_backup import backup_group

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    archive = _archive(tmp_path, files)
    with patch("dango.cli.commands.local_backup.require_project_context", return_value=project):
        return CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": project}
        )


@pytest.mark.parametrize(
    ("files", "warned"),
    [(["data/warehouse.duckdb"], True), (["notebooks/a.py"], False)],
)
def test_a_local_restore_warns_only_when_it_restores_the_warehouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: list[str], warned: bool
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    result = _local_restore(tmp_path, monkeypatch, files, project)
    assert result.exit_code == 0, result.output
    output = _plain(result.output)
    assert [part in output for part in _WARNING] == [warned] * len(_WARNING), output
    assert output.isascii()


def test_an_incomplete_local_restore_still_warns_about_the_restored_warehouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (project / "notebooks").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    result = _local_restore(
        tmp_path, monkeypatch, ["data/warehouse.duckdb", "notebooks/a.py"], project
    )
    assert result.exit_code != 0 and "Restore incomplete" in result.output, result.output
    assert all(part in _plain(result.output) for part in _WARNING), result.output


# --- server restores ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("files", "warned"),
    [(["data/warehouse.duckdb"], True), (["notebooks/a.py"], False)],
)
def test_a_server_restore_from_an_archive_warns_only_with_a_warehouse(
    tmp_path: Path, files: list[str], warned: bool
) -> None:
    """The path of ``remote rollback`` and ``remote backup restore --from-local``."""
    project = tmp_path / "project"
    project.mkdir()
    with (
        patch.object(backup, "PROJECT_DIR", str(project)),
        patch.object(backup, "RESTORE_STAGING_ROOT", str(tmp_path / "root")),
        patch.object(backup, "create_backup", MagicMock()),
        patch.object(backup, "stop_services"),
        patch.object(backup, "start_services"),
        patch.object(backup, "verify_health", return_value=True),
        patch.object(backup, "_get_metabase_volume_path", return_value=None),
        patch("dango.platform.cloud.runner_reapply.reapply", return_value=None),
    ):
        result = backup.restore_from_archive(
            ShellSSH(tmp_path / "shim"), str(_archive(tmp_path, files))
        )
    text = " | ".join(result.warnings)
    assert [part in text for part in _WARNING] == [warned] * len(_WARNING), text


@pytest.mark.parametrize(
    ("files", "warned"),
    [(["data/warehouse.duckdb"], True), (["notebooks/a.py"], False)],
)
def test_a_spaces_restore_returns_the_warning_only_with_a_warehouse(
    tmp_path: Path, files: list[str], warned: bool
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    top = tmp_path / "backup-1"
    _content(tmp_path, files).rename(top)
    returned: list[list[str]] = []
    run_spaces_restore(tmp_path, project, top.name, returned=returned)
    text = " | ".join(returned[0])
    assert [part in text for part in _WARNING] == [warned] * len(_WARNING), text
    assert text.isascii()
