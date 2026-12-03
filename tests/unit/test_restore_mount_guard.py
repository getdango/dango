"""tests/unit/test_restore_mount_guard.py

A server restore refuses to replace a directory that has anything mounted inside it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dango.exceptions import CloudProvisioningError
from dango.platform.cloud import backup
from dango.platform.cloud import backup_restore as br
from tests.factories.backup_shell import STAT_SHIM, ShellSSH, run_spaces_restore

pytestmark = pytest.mark.unit

_REFUSAL = "something is mounted inside"
_UNREADABLE = "cannot be read"


def _escape(path: str) -> str:
    """*path* as the kernel writes it in ``/proc/self/mountinfo``."""
    for char, code in (("\\", "134"), (" ", "040"), ("\t", "011"), ("\n", "012")):
        path = path.replace(char, "\\" + code)
    return path


def _mount_table(tmp_path: Path, *mount_points: str) -> Path:
    """A mountinfo-format file listing the usual system mounts and *mount_points*."""
    rows = [
        f"{n} 1 8:1 / {_escape(point)} rw,relatime shared:{n} - ext4 /dev/sda1 rw"
        for n, point in enumerate(["/", "/proc", *mount_points], start=20)
    ]
    table = tmp_path / "mountinfo"
    table.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return table


def _layout(tmp_path: Path, project_name: str = "project") -> Path:
    """A project ``notebooks/``, a staged archive copy and an empty holding directory."""
    project = tmp_path / project_name
    (project / "notebooks" / "sub").mkdir(parents=True)
    (project / "notebooks" / "old.py").write_text("OLD\n")
    (project / "notebooks" / "sub" / "deep.py").write_text("DEEP\n")
    (tmp_path / "stage" / "notebooks").mkdir(parents=True)
    (tmp_path / "stage" / "notebooks" / "new.py").write_text("NEW\n")
    (tmp_path / "kept").mkdir()
    return project


def _restore(tmp_path: Path, project: Path, table: Path) -> subprocess.CompletedProcess[str]:
    """Run the generated step under dash against mount table *table*; ``runuser`` is dropped."""
    shim = tmp_path / "shim"
    shim.mkdir(exist_ok=True)
    (shim / "stat").write_text(STAT_SHIM)
    (shim / "stat").chmod(0o755)
    with patch.object(br, "MOUNT_TABLE", str(table), create=True):
        cmd = br.restore_backup_dir_cmd(
            str(tmp_path / "stage"), str(project), "notebooks", str(tmp_path / "kept")
        )
    return subprocess.run(
        ["dash", "-c", cmd.replace(br.AS_SERVICE_USER + " ", "")],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}"},
    )


def _inodes(root: Path) -> dict[str, int]:
    return {str(p.relative_to(root)): p.lstat().st_ino for p in [root, *root.rglob("*")]}


def _assert_refused(
    tmp_path: Path, project: Path, result: subprocess.CompletedProcess[str], before: dict[str, int]
) -> None:
    assert result.returncode != 0, result.stderr
    assert "Traceback" not in result.stderr
    assert _inodes(project / "notebooks") == before
    assert list((tmp_path / "kept").iterdir()) == []


@pytest.mark.parametrize(
    ("project_name", "inside"),
    [
        ("project", "ext"),
        ("project", "sub/deeper/mnt"),
        ("project", "with space"),
        ("project", "tab\there"),
        ("project", "line\nbreak"),
        ("project", "back\\slash"),
        ("project", "back\\040literal"),
        ("project", "café"),
        ("my project", "ext"),
    ],
)
def test_a_mount_inside_the_directory_refuses_the_replace(
    tmp_path: Path, project_name: str, inside: str
) -> None:
    project = _layout(tmp_path, project_name)
    mount = f"{os.path.realpath(project)}/notebooks/{inside}"
    before = _inodes(project / "notebooks")
    result = _restore(tmp_path, project, _mount_table(tmp_path, mount))
    assert _REFUSAL in result.stderr, result.stderr
    _assert_refused(tmp_path, project, result, before)


def test_a_symlinked_project_path_is_resolved_before_comparing(tmp_path: Path) -> None:
    real = _layout(tmp_path, "real-project")
    link = tmp_path / "project-link"
    link.symlink_to(real)
    table = _mount_table(tmp_path, f"{os.path.realpath(real)}/notebooks/ext")
    before = _inodes(real / "notebooks")
    result = _restore(tmp_path, link, table)
    assert _REFUSAL in result.stderr, result.stderr
    _assert_refused(tmp_path, real, result, before)


def test_mounts_elsewhere_do_not_block_the_replace(tmp_path: Path) -> None:
    project = _layout(tmp_path)
    base = os.path.realpath(project)
    table = _mount_table(
        tmp_path,
        os.path.dirname(base),
        base,
        f"{base}/notebooks-old/ext",
        f"{base}/data",
        f"{base}/scripts/notebooks/ext",
    )
    result = _restore(tmp_path, project, table)
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in (project / "notebooks").iterdir()) == ["new.py"]


def test_a_symlinked_directory_is_renamed_as_a_link(tmp_path: Path) -> None:
    """Only the link moves, so a mount under its target is not inside what is moved."""
    project = _layout(tmp_path)
    target = tmp_path / "elsewhere"
    (project / "notebooks").rename(target)
    (project / "notebooks").symlink_to(target)
    before = _inodes(target)
    table = _mount_table(tmp_path, f"{os.path.realpath(target)}/sub")
    result = _restore(tmp_path, project, table)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "kept" / "notebooks").is_symlink()
    assert _inodes(target) == before


@pytest.mark.parametrize(
    "content", [None, "", "garbage\n", "20 1 8:1 /\n"], ids=["directory", "empty", "word", "short"]
)
def test_a_mount_table_that_cannot_be_read_refuses_the_replace(
    tmp_path: Path, content: str | None
) -> None:
    project = _layout(tmp_path)
    table = tmp_path / "mountinfo"
    if content is None:
        table.mkdir()
    else:
        table.write_text(content, encoding="utf-8")
    before = _inodes(project / "notebooks")
    result = _restore(tmp_path, project, table)
    assert _UNREADABLE in result.stderr, result.stderr
    _assert_refused(tmp_path, project, result, before)


def test_a_missing_mount_table_refuses_the_replace_on_linux(tmp_path: Path) -> None:
    """Servers are Linux and always have the table; other test hosts have none at all."""
    project = _layout(tmp_path)
    before = _inodes(project / "notebooks")
    result = _restore(tmp_path, project, tmp_path / "no-such-table")
    if sys.platform.startswith("linux"):
        assert _UNREADABLE in result.stderr, result.stderr
        _assert_refused(tmp_path, project, result, before)
    else:
        assert result.returncode == 0, result.stderr


def test_only_the_move_aside_checks_the_server_mount_table() -> None:
    """The undo moves must always run: refusing one would leave the old directory in holding."""
    cmd = br.restore_backup_dir_cmd("/s", "/p", "notebooks", "/k")
    assert cmd.count("/proc/self/mountinfo") == 1
    assert "/p/notebooks /k/notebooks /proc/self/mountinfo; fi" in cmd


def _archive(tmp_path: Path) -> tuple[Path, Path]:
    project = _layout(tmp_path)
    top = tmp_path / "backup-1"
    (top / "notebooks").mkdir(parents=True)
    (top / "notebooks" / "new.py").write_text("NEW\n")
    (top / "manifest.json").write_text("{}")
    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(str(top), arcname="backup-1")
    return archive, project


def test_server_restore_refuses_and_keeps_the_directory(tmp_path: Path) -> None:
    archive, project = _archive(tmp_path)
    root = tmp_path / "root"
    table = _mount_table(tmp_path, f"{os.path.realpath(project)}/notebooks/sub")
    before = _inodes(project / "notebooks")
    with (
        patch.object(br, "MOUNT_TABLE", str(table), create=True),
        patch.object(backup, "PROJECT_DIR", str(project)),
        patch.object(backup, "RESTORE_STAGING_ROOT", str(root)),
        patch.object(backup, "create_backup", return_value=MagicMock(archive_path="s")),
        patch.object(backup, "stop_services"),
        patch.object(backup, "start_services") as start,
        patch.object(backup, "verify_health", return_value=True),
        patch.object(backup, "_get_metabase_volume_path", return_value=None),
        pytest.raises(CloudProvisioningError, match=_REFUSAL),
    ):
        backup.restore_from_archive(ShellSSH(tmp_path / "shim"), str(archive))
    start.assert_called_once()
    assert _inodes(project / "notebooks") == before  # still there after the cleanup ran
    assert not [p for p in root.iterdir() if "dango-restore-" in p.name]


def test_scheduled_restore_refuses_and_keeps_the_directory(tmp_path: Path) -> None:
    _unused, project = _archive(tmp_path)
    table = _mount_table(tmp_path, f"{os.path.realpath(project)}/notebooks/sub")
    before = _inodes(project / "notebooks")
    events: list[str] = []
    with (
        patch.object(br, "MOUNT_TABLE", str(table), create=True),
        pytest.raises(CloudProvisioningError, match=_REFUSAL),
    ):
        run_spaces_restore(tmp_path, project, "backup-1", events=events)
    assert events[-1] == "start"
    assert _inodes(project / "notebooks") == before
    assert list((tmp_path / "private").iterdir()) == []
