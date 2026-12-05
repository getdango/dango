"""tests/unit/test_local_restore_hard_links.py

A safety backup of files that have several names (hard links) can itself be restored.
"""

from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _own_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    (project / ".dango").mkdir(parents=True)
    return project


def _linked(project: Path, names: tuple[str, ...], data: bytes) -> None:
    """Create one file holding *data* under every name in *names*."""
    first = project / names[0]
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_bytes(data)
    for name in names[1:]:
        other = project / name
        other.parent.mkdir(parents=True, exist_ok=True)
        os.link(first, other)


def _archive(tmp_path: Path) -> Path:
    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tf:
        info = tarfile.TarInfo("backup-1/data/uploads/new.csv")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    return archive


def _restore(project: Path, archive: Path) -> Any:
    from dango.cli.commands.local_backup import backup_group

    with patch("dango.cli.commands.local_backup.require_project_context", return_value=project):
        return CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": project}
        )


def _safety_backup(project: Path) -> Path:
    (safety,) = (project / ".dango" / "backups").glob("pre-restore-*.tar.gz")
    return safety


@pytest.mark.parametrize(
    "names",
    [
        # two names inside one backed-up directory, as a local ``git clone`` makes them
        ("custom_sources/a/obj", "custom_sources/b/obj"),
        # three names across backed-up directories
        ("custom_sources/obj", "notebooks/obj", "scripts/obj"),
        # an individually backed-up file and a file inside a backed-up directory
        ("dbt/packages.yml", "scripts/packages.yml"),
        # two individually backed-up files
        ("dbt/packages.yml", ".dango/monitors.yml"),
    ],
    ids=["one-directory", "three-directories", "file-and-directory", "two-files"],
)
def test_a_safety_backup_of_hard_linked_files_restores(
    tmp_path: Path, names: tuple[str, ...]
) -> None:
    from dango.platform.cloud.backup_restore import unsafe_tar_members

    project = _project(tmp_path)
    data = b"shared: content\n"
    _linked(project, names, data)

    first = _restore(project, _archive(tmp_path))
    assert first.exit_code == 0, first.output
    safety = _safety_backup(project)
    assert unsafe_tar_members(safety) == []
    with tarfile.open(safety) as tf:
        for name in names:
            member = tf.getmember(name)
            assert member.isreg() and member.size == len(data), name
            handle = tf.extractfile(member)
            assert handle is not None
            assert handle.read() == data, name

    for name in names:
        (project / name).unlink()
    back = _restore(project, safety)
    assert back.exit_code == 0, back.output
    for name in names:
        assert (project / name).read_bytes() == data, name


def test_a_safety_backup_still_leaves_links_out(tmp_path: Path) -> None:
    project = _project(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_bytes(b"outside the project")
    (project / "scripts").mkdir()
    (project / "scripts" / "kept.py").write_bytes(b"kept")
    (project / "scripts" / "file_link").symlink_to(outside / "private.txt")
    (project / "scripts" / "dir_link").symlink_to(outside, target_is_directory=True)

    result = _restore(project, _archive(tmp_path))
    assert result.exit_code == 0, result.output
    with tarfile.open(_safety_backup(project)) as tf:
        names = set(tf.getnames())
        assert all(m.isreg() or m.isdir() for m in tf.getmembers())
    assert "scripts/kept.py" in names
    assert not {n for n in names if "link" in n or "private" in n}, names
    assert "Not in safety backup" in result.output
