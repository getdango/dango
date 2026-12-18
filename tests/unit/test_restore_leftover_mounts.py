"""tests/unit/test_restore_leftover_mounts.py

Cleanup of restore leftovers never deletes a directory that has anything mounted at or below it.
"""

from __future__ import annotations

import ast
import getpass
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.cli.commands.remote import remote
from dango.exceptions import CloudProvisioningError
from dango.platform.cloud import backup, restore_rename
from dango.platform.cloud import backup_restore as br
from dango.platform.cloud.ssh import CommandResult, SSHManager
from tests.factories.backup_shell import ShellSSH, run_spaces_restore

pytestmark = pytest.mark.unit


def _escape(path: str) -> str:
    """*path* as the kernel writes it in ``/proc/self/mountinfo``."""
    for char, code in (("\\", "134"), (" ", "040"), ("\t", "011"), ("\n", "012")):
        path = path.replace(char, "\\" + code)
    return path


def _write_table(table: Path, *mount_points: str) -> Path:
    """A mountinfo-format file listing the usual system mounts and *mount_points*."""
    rows = [
        f"{n} 1 8:1 / {_escape(point)} rw,relatime shared:{n} - ext4 /dev/sda1 rw"
        for n, point in enumerate(["/", "/proc", *mount_points], start=20)
    ]
    table.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return table


def _leftover(root: Path, name: str, inside: str = "notebooks/ext") -> Path:
    """A leftover directory holding one file, the stand-in for mounted data."""
    directory = root / name
    (directory / inside).mkdir(parents=True)
    (directory / inside / "precious.txt").write_text("keep me\n")
    old = time.time() - 7 * 3600
    os.utime(directory, (old, old))
    return directory


def _bash(command: str) -> CommandResult:
    proc = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    return CommandResult(stdout=proc.stdout, stderr=proc.stderr, exit_code=proc.returncode)


class _LocalSSH:
    """Runs each command locally; the sweep is pointed away from the real ``/tmp``."""

    def __init__(self, fake_tmp: Path) -> None:
        self.fake_tmp = fake_tmp
        self.commands: list[str] = []

    def exec_command(self, command: str, timeout: int = 60, **_kw: object) -> CommandResult:
        self.commands.append(command)
        if command.startswith("find /tmp "):
            command = command.replace("find /tmp ", f"find {shlex.quote(str(self.fake_tmp))} ", 1)
            # the test user stands in for root
            command = command.replace("-user root", f"-user {getpass.getuser()}", 1)
        assert not command.startswith("find /tmp ")
        return _bash(command)


def _sweep(tmp_path: Path, root: Path, table: Path) -> tuple[_LocalSSH, MagicMock]:
    (tmp_path / "fake-tmp").mkdir(exist_ok=True)
    ssh = _LocalSSH(tmp_path / "fake-tmp")
    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        patch.object(backup, "RESTORE_STAGING_ROOT", str(root)),
        patch.object(backup, "BACKUP_DIR", str(tmp_path / "backups")),
        patch.object(backup, "_logger") as logger,
    ):
        backup._sweep_stale_leftovers(cast(SSHManager, ssh))
    return ssh, logger


def _remove(table: Path, *paths: Path) -> MagicMock:
    ssh = MagicMock()
    ssh.exec_command.side_effect = lambda c, **_k: _bash(c)
    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        patch.object(backup, "_logger") as logger,
    ):
        backup._remove_leftovers(ssh, [str(p) for p in paths])
    return logger


def _warned(logger: MagicMock, path: Path) -> bool:
    return any(str(path) in str(call) for call in logger.warning.call_args_list)


#: Where the mount is, relative to the leftover directory ("" = the directory itself).
_LAYOUTS = [
    "",
    "notebooks",
    "notebooks/ext",
    "notebooks/with space",
    "notebooks/tab\there",
    "notebooks/line\nbreak",
    "notebooks/back\\slash",
    "notebooks/back\\040literal",
    "notebooks/café",
]
_CLEANUPS = ["sweep", "remove"]


def _run_cleanup(kind: str, tmp_path: Path, root: Path, table: Path, *paths: Path) -> MagicMock:
    """Run the backup-start sweep or the explicit removal; return the logger it used."""
    if kind == "sweep":
        return _sweep(tmp_path, root, table)[1]
    return _remove(table, *paths)


@pytest.mark.parametrize("kind", _CLEANUPS)
@pytest.mark.parametrize("inside", _LAYOUTS)
@pytest.mark.parametrize("root_name", ["restore", "restore dir"])
def test_a_leftover_with_a_mount_is_kept_and_the_others_are_removed(
    tmp_path: Path, kind: str, inside: str, root_name: str
) -> None:
    root = tmp_path / root_name
    mounted = _leftover(root, "dango-restore-kept-aaa", inside or "notebooks")
    # same leading name: a mount in one must not keep the other, and the reverse
    clean = _leftover(root, "dango-restore-kept-aa")
    other = _leftover(root, "dango-restore-staging-bbb")
    point = os.path.join(os.path.realpath(mounted), inside).rstrip("/")
    table = _write_table(tmp_path / "mountinfo", point)
    logger = _run_cleanup(kind, tmp_path, root, table, mounted, clean, other)
    assert (mounted / (inside or "notebooks") / "precious.txt").exists()
    assert not clean.exists() and not other.exists()
    assert _warned(logger, mounted), logger.warning.call_args_list


@pytest.mark.parametrize("kind", _CLEANUPS)
def test_a_symlinked_parent_is_resolved_before_comparing(tmp_path: Path, kind: str) -> None:
    (tmp_path / "real" / "restore").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    root = tmp_path / "link" / "restore"
    mounted = _leftover(root, "dango-restore-kept-aaa")
    table = _write_table(tmp_path / "mountinfo", f"{os.path.realpath(mounted)}/notebooks/ext")
    _run_cleanup(kind, tmp_path, root, table, mounted)
    assert (mounted / "notebooks" / "ext" / "precious.txt").exists()


@pytest.mark.parametrize("kind", _CLEANUPS)
def test_mounts_above_or_beside_do_not_keep_a_leftover(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "restore"
    leftover = _leftover(root, "dango-restore-kept-aaa")
    real = os.path.realpath(leftover)
    table = _write_table(
        tmp_path / "mountinfo", os.path.dirname(real), f"{real}-other", f"{real}x/ext"
    )
    _run_cleanup(kind, tmp_path, root, table, leftover)
    assert not leftover.exists()


@pytest.mark.parametrize("kind", _CLEANUPS)
@pytest.mark.parametrize(
    "content",
    [None, "", "garbage\n", "20 1 8:1 / / rw - ext4 a rw\n20 1 8:1 /\n"],
    ids=["directory", "empty", "word", "one-short-line"],
)
def test_an_unreadable_mount_table_keeps_every_leftover(
    tmp_path: Path, kind: str, content: str | None
) -> None:
    root = tmp_path / "restore"
    leftover = _leftover(root, "dango-restore-kept-aaa")
    table = tmp_path / "mountinfo"
    if content is None:
        table.mkdir()
    else:
        table.write_text(content, encoding="utf-8")
    logger = _run_cleanup(kind, tmp_path, root, table, leftover)
    assert (leftover / "notebooks" / "ext" / "precious.txt").exists()
    assert _warned(logger, leftover), logger.warning.call_args_list


@pytest.mark.parametrize("raises", [False, True], ids=["exit", "raises"])
def test_a_check_that_cannot_run_keeps_the_leftover_and_never_raises(raises: bool) -> None:
    """Whatever stops the check from answering, nothing is deleted."""
    ssh = MagicMock()
    ssh.exec_command.return_value = CommandResult("", "python3: not found", 127)
    if raises:
        ssh.exec_command.side_effect = OSError("gone")
    with patch.object(backup, "_logger"):
        backup._remove_leftovers(ssh, ["/srv/dango/.restore/dango-restore-kept-a"])
    assert not [c for c in ssh.exec_command.call_args_list if c.args[0].startswith("rm ")]


def _mounting(table: Path, create: Callable[..., Path], match: str) -> Callable[..., Path]:
    """Wrap *create* so a directory whose name has *match* gets a mount listed below it."""
    mounted: list[str] = []

    def wrapper(*args: Any, **kwargs: Any) -> Path:
        path = Path(create(*args, **kwargs))
        if match in path.name:
            (path / "ext").mkdir()
            (path / "ext" / "precious.txt").write_text("keep me\n")
            mounted.append(f"{os.path.realpath(path)}/ext")
            _write_table(table, *mounted)
        return path

    return wrapper


def _spaces_layout(tmp_path: Path, *, with_h2: bool = False) -> Path:
    project = tmp_path / "project"
    (project / "notebooks").mkdir(parents=True)
    top = tmp_path / "backup-1"
    (top / "notebooks").mkdir(parents=True)
    (top / "notebooks" / "new.py").write_text("NEW\n")
    (top / "manifest.json").write_text("{}")
    (top / ".dango").mkdir()
    (top / ".dango" / "metabase.yml").write_text("site_name: x\n")
    if with_h2:
        (top / "metabase").mkdir()
        (top / "metabase" / "metabase.db.mv.db").write_bytes(b"h2")
    return project


def _kept_files(root: Path, prefix: str) -> list[Path]:
    return list(root.glob(f"{prefix}-*/ext/precious.txt"))


@pytest.mark.parametrize(
    "prefix", ["dango-restore-staging", "dango-restore-meta", "dango-restore-kept"]
)
def test_scheduled_restore_keeps_a_mounted_leftover_and_succeeds(
    tmp_path: Path, prefix: str
) -> None:
    from dango.platform.cloud import scheduled_backup as sb

    project = _spaces_layout(tmp_path)
    table = _write_table(tmp_path / "mountinfo")
    private = tmp_path / "private"
    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        patch.object(sb, "_private_restore_dir", _mounting(table, sb._private_restore_dir, prefix)),
        patch.object(sb, "_logger") as logger,
    ):
        run_spaces_restore(tmp_path, project, "backup-1")
    assert (project / "notebooks" / "new.py").exists()
    assert len(_kept_files(private, prefix)) == 1
    # every other leftover of the same restore was still removed
    assert [p.name.startswith(prefix) for p in private.iterdir()] == [True]
    assert _warned(logger, next(private.iterdir()))


def test_scheduled_restore_refused_early_keeps_a_mounted_staging(tmp_path: Path) -> None:
    from dango.platform.cloud import scheduled_backup as sb

    project = _spaces_layout(tmp_path, with_h2=True)
    table = _write_table(tmp_path / "mountinfo")
    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        patch.object(sb, "_private_restore_dir", _mounting(table, sb._private_restore_dir, "stag")),
        pytest.raises(CloudProvisioningError, match="Metabase"),
    ):
        run_spaces_restore(tmp_path, project, "backup-1")
    assert len(_kept_files(tmp_path / "private", "dango-restore-staging")) == 1


def test_a_private_directory_that_failed_setup_is_not_removed_through_a_mount(
    tmp_path: Path,
) -> None:
    from dango.platform.cloud import scheduled_backup as sb

    root = tmp_path / "private"
    table = _write_table(tmp_path / "mountinfo")
    mkdtemp = _mounting(table, tempfile.mkdtemp, "dango-restore-kept")

    def run_local(command: list[str], **_kw: object) -> str:
        if command[-1] != str(root):
            raise CloudProvisioningError("chown failed")
        return ""

    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        patch.object(br, "RESTORE_PRIVATE_ROOT", str(root)),
        patch.object(br, "SRV_ROOT", str(tmp_path / "no-srv")),
        patch.object(sb, "_run_local", run_local),
        patch.object(sb.tempfile, "mkdtemp", lambda **kw: str(mkdtemp(**kw))),
        pytest.raises(CloudProvisioningError, match="chown failed"),
    ):
        sb._private_restore_dir("dango-restore-kept")
    assert len(_kept_files(root, "dango-restore-kept")) == 1


def test_scheduled_backup_staging_with_a_mount_is_kept(tmp_path: Path) -> None:
    from dango.platform.cloud import scheduled_backup as sb

    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "tmp").mkdir()
    table = _write_table(tmp_path / "mountinfo")
    mkdtemp = _mounting(table, tempfile.mkdtemp, "dango-backup.")
    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        patch.object(tempfile, "tempdir", str(tmp_path / "tmp")),
        patch.object(sb.tempfile, "mkdtemp", lambda **kw: str(mkdtemp(**kw))),
        patch.object(sb, "PROJECT_DIR", project),
        patch.object(sb, "BACKUP_DIR", tmp_path / "backups"),
        patch.object(sb, "_stop_services"),
        patch.object(sb, "_start_services") as start,
        patch.object(sb, "_checkpoint_databases", return_value=[]),
        patch.object(sb, "_get_metabase_volume_path", return_value=None),
    ):
        archive, _manifest, _warnings = sb._create_local_archive("scheduled")
    assert archive.exists()
    start.assert_called_once()
    kept = list((tmp_path / "tmp").glob("dango-backup.*/ext/precious.txt"))
    assert len(kept) == 1


def test_a_failed_extraction_keeps_a_mounted_staging(tmp_path: Path) -> None:
    staging = _leftover(tmp_path, "dango-restore-staging-aaa")
    table = _write_table(tmp_path / "mountinfo", f"{os.path.realpath(staging)}/notebooks/ext")
    ssh = MagicMock()
    ssh.exec_command.side_effect = lambda c, **_k: _bash(c)
    broken = tmp_path / "broken.tar.gz"
    broken.write_bytes(b"not a tar")
    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        pytest.raises(CloudProvisioningError, match="extract_archive"),
    ):
        br.extract_checked_archive(ssh, str(broken), str(staging), ["data"])
    assert (staging / "notebooks" / "ext" / "precious.txt").exists()


def test_the_upload_directory_is_not_removed_when_it_has_a_mount(tmp_path: Path) -> None:
    """``backup restore --from-local`` removes its upload directory through the same check."""
    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, "w:gz"):
        pass
    table = _write_table(tmp_path / "mountinfo")
    commands: list[str] = []

    def exec_command(command: str, **_kw: object) -> CommandResult:
        commands.append(command)
        if "dango-restore-upload-" in command and "mkdir -m 0700" in command:
            directory = shlex.split(command)[-1]
            _write_table(table, f"{os.path.realpath(directory)}/ext")
        if command.startswith("python3 -I -c "):
            return _bash(command)
        return CommandResult("", "", 0)

    ssh = MagicMock()
    ssh.exec_command.side_effect = exec_command
    ssh.connect.return_value = ssh
    result = backup.RestoreResult("r", True, True, 1.0)
    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        patch("dango.cli.utils.require_project_context", return_value=tmp_path),
        patch("dango.config.loader.ConfigLoader"),
        patch("dango.platform.cloud.ssh.SSHManager", return_value=ssh),
        patch("dango.platform.cloud.backup.restore_from_archive", return_value=result),
    ):
        CliRunner().invoke(
            remote,
            ["backup", "restore", str(archive), "--from-local", "-y"],
            catch_exceptions=False,
        )
    assert any("dango-restore-upload-" in c for c in commands)
    assert not [c for c in commands if c.startswith("rm -rf")]


@pytest.mark.parametrize(("platform", "kept"), [("linux", True), ("darwin", False)])
def test_a_missing_mount_table_keeps_the_leftover_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, kept: bool
) -> None:
    """Servers are Linux and always have the table; other test hosts have none at all."""
    monkeypatch.setattr(sys, "platform", platform)
    reason = restore_rename.kept_reason(str(tmp_path / "x"), str(tmp_path / "no-such-table"))
    assert bool(reason) is kept


def test_a_failed_rm_after_a_clear_check_is_still_reported() -> None:
    ssh = MagicMock()
    ssh.exec_command.side_effect = lambda c, **_k: CommandResult("", "", int(c.startswith("rm ")))
    with patch.object(backup, "_logger") as logger:
        backup._remove_leftovers(ssh, ["/s/dango-restore-meta-a", "/s/dango-restore-kept-a"])
    assert ssh.exec_command.call_args_list[-1].args[0] == (
        "rm -rf /s/dango-restore-meta-a /s/dango-restore-kept-a"
    )
    (call,) = logger.warning.call_args_list
    assert call.args[0] == "temporary_directory_not_removed"
    assert call.kwargs["paths"] == ["/s/dango-restore-meta-a", "/s/dango-restore-kept-a"]


def test_server_restore_with_a_mounted_leftover_still_succeeds(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    top = tmp_path / "backup-1"
    (top / "data").mkdir(parents=True)
    (top / "data" / "warehouse.duckdb").write_bytes(b"db")
    (top / "manifest.json").write_text("{}")
    archive = tmp_path / "a.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(str(top), arcname="backup-1")
    root = tmp_path / "private"
    table = _write_table(tmp_path / "mountinfo")
    real_make = backup.make_private_dir

    def make(ssh: Any, prefix: str, **kwargs: Any) -> str:
        path = real_make(ssh, prefix, **kwargs)
        if prefix == "dango-restore-kept":
            _write_table(table, f"{os.path.realpath(path)}/ext")
        return path

    with (
        patch.object(restore_rename, "MOUNT_TABLE", str(table)),
        patch.object(backup, "make_private_dir", make),
        patch.object(backup, "PROJECT_DIR", str(project)),
        patch.object(backup, "RESTORE_STAGING_ROOT", str(root)),
        patch.object(backup, "create_backup", return_value=MagicMock(archive_path="s")),
        patch.object(backup, "stop_services"),
        patch.object(backup, "start_services"),
        patch.object(backup, "verify_health", return_value=True),
        patch.object(backup, "_get_metabase_volume_path", return_value=None),
    ):
        result = backup.restore_from_archive(ShellSSH(tmp_path / "shim"), str(archive))
    assert result.services_restarted and result.health_check_passed
    assert (project / "data" / "warehouse.duckdb").read_bytes() == b"db"
    assert [p.name.startswith("dango-restore-kept-") for p in root.iterdir()] == [True]


def test_the_server_programs_parse_on_python_3_10_and_survive_find() -> None:
    for program in (restore_rename._PROGRAM, restore_rename._CHECK_PROGRAM):
        ast.parse(program, feature_version=(3, 10))
    # ``find -exec`` substitutes the path for this anywhere in an argument
    assert "{}" not in restore_rename._CHECK_PROGRAM
