"""tests/unit/test_destroy_mount_guard.py

``deploy destroy`` (BYOS) deletes nothing through a mount, and never reports a partial destroy as done.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner, Result

from dango.cli.commands.deploy import deploy
from dango.platform.cloud import restore_rename
from dango.platform.cloud.ssh import CommandResult

pytestmark = pytest.mark.unit


def _home(tmp_path: Path) -> str:
    """A made-up home with no link above it (macOS links ``/home`` elsewhere)."""
    return str(tmp_path.resolve() / "home" / "dango")


def _line(mount_point: str) -> str:
    return f"36 35 98:0 / {mount_point} rw,noatime - ext4 /dev/sdb1 rw\n"


class _Server:
    """Fake root SSH session that runs the real mount checks in ``sh`` against a made-up table.

    Only commands carrying the mount-check program are executed; everything else (``rm``,
    ``userdel``, ``systemctl``, Docker) is recorded and answered, never run.
    """

    def __init__(self, tmp_path: Path, *mounts: str, passwd_home: str = "") -> None:
        self.table = tmp_path / "mountinfo"
        home = passwd_home or _home(tmp_path)
        self.mount(*mounts)
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        os.symlink(sys.executable, self.bin / "python3")
        self.stub("id", "echo 998")
        self.stub("getent", f"echo 'dango:x:998:998::{home}:/bin/bash'")
        self.commands: list[str] = []
        self.fail: dict[str, int] = {}
        self.raise_on: str | None = None
        self.mount_after: tuple[str, str] | None = None

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def mount(self, *mounts: str) -> None:
        text = "".join(_line(m) for m in ("/", "/proc", *mounts))
        self.table.write_text(text, encoding="utf-8")

    def connect(self, _ip: str, **_kw: Any) -> None:
        return None

    def disconnect(self) -> None:
        return None

    def exec_command(self, command: str, timeout: int | None = None, **_kw: Any) -> CommandResult:
        if restore_rename.KEPT_MARKER.strip() in command:
            assert "rm -rf" not in command and "userdel" not in command
            self.commands.append("MOUNT-CHECK")
            env = {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
            done = subprocess.run(
                ["sh", "-c", command], capture_output=True, text=True, env=env, check=False
            )
            return CommandResult(done.stdout, done.stderr, done.returncode)
        self.commands.append(command)
        if self.raise_on and self.raise_on in command:
            raise OSError("connection lost")
        if self.mount_after and self.mount_after[0] in command:
            self.mount(self.mount_after[1])
        for needle, code in self.fail.items():
            if needle in command:
                return CommandResult("", f"{needle}: failed", code)
        # No compose helper on this server, so the legacy commands are used.
        return CommandResult("", "", 1 if command.startswith('[ -n "$(find ') else 0)

    def ran(self, needle: str) -> bool:
        return any(needle in c for c in self.commands)


def _destroy(server: _Server, tmp_path: Path, *, key_exists: bool = True) -> tuple[Result, Path]:
    cfg = MagicMock(provider="byos", droplet_ip="1.2.3.4", domain=None, ssh_key_path="k")
    (tmp_path / ".dango").mkdir(exist_ok=True)
    cloud_yml = tmp_path / ".dango" / "cloud.yml"
    cloud_yml.write_text("x", encoding="utf-8")
    key = tmp_path / "key"
    if key_exists:
        key.write_text("k", encoding="utf-8")
    with (
        patch("dango.cli.commands.deploy._load_deploy_config", return_value=(cfg, tmp_path)),
        patch("dango.cli.commands.deploy._resolve_key_path", return_value=key),
        patch("dango.cli.commands.backup_notices.print_secrets_reminder"),
        patch("dango.platform.cloud.ssh.SSHManager", return_value=server),
        patch("dango.platform.cloud.backup.get_remote_compose_project_name", return_value="d-1"),
        patch.object(restore_rename, "MOUNT_TABLE", str(server.table)),
    ):
        result = CliRunner().invoke(deploy, ["destroy", "--force"])
    return result, cloud_yml


def _flat(result: Result) -> str:
    return " ".join(result.output.split())


def _assert_incomplete(result: Result, cloud_yml: Path) -> str:
    out = _flat(result)
    assert result.exit_code != 0, out
    assert cloud_yml.exists(), out
    assert "deployment destroyed" not in out
    assert "Server cleaned up" not in out
    assert ".dango/cloud.yml was kept" in out
    return out


_DESTRUCTIVE = ("systemctl", "docker compose", "rm -", "userdel")


@pytest.mark.parametrize(
    "mount",
    [
        "/srv/dango",
        "/srv/dango/project/data",
        "/srv/dango/.restore/dango-restore-kept-1/notebooks/ext",
        "{home}",
        "{home}/shared",
    ],
)
def test_a_mount_refuses_before_anything_is_stopped_or_deleted(tmp_path: Path, mount: str) -> None:
    mount = mount.format(home=_home(tmp_path))
    server = _Server(tmp_path, mount)
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert not [c for c in server.commands if any(word in c for word in _DESTRUCTIVE)]
    assert f"'{mount}'" in out
    assert "Nothing on the server was stopped or deleted" in out
    assert "Unmount" in out and "run `dango deploy destroy` again" in out


def test_every_mount_point_is_named(tmp_path: Path) -> None:
    home = _home(tmp_path)
    server = _Server(tmp_path, "/srv/dango/a", "/srv/dango/with\\040space", f"{home}/b")
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    for name in ("'/srv/dango/a'", "'/srv/dango/with space'", f"'{home}/b'"):
        assert name in out


@pytest.mark.parametrize("table", ["unreadable", "unparseable", "empty"])
def test_a_mount_table_that_cannot_be_used_refuses(tmp_path: Path, table: str) -> None:
    server = _Server(tmp_path)
    if table == "unreadable":
        server.table.unlink()
        server.table.mkdir()
    else:
        server.table.write_text("short\n" if table == "unparseable" else "", encoding="utf-8")
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert not [c for c in server.commands if any(word in c for word in _DESTRUCTIVE)]
    assert "cannot be read" in out


def test_a_check_that_cannot_run_refuses(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    (server.bin / "python3").unlink()
    server.stub("python3", "echo 'python3: not found \u00e9' >&2; exit 127")
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert not [c for c in server.commands if any(word in c for word in _DESTRUCTIVE)]
    assert "could not be checked for mounts" in out and "python3: not found \\xe9" in out


def test_the_home_checked_is_the_one_in_passwd(tmp_path: Path) -> None:
    other = str(tmp_path.resolve() / "var-lib-dango")
    server = _Server(tmp_path, f"{other}/ext", passwd_home=f"{other}/")
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert f"'{other}/ext'" in out
    assert not server.ran("userdel")


def test_an_unknown_home_refuses(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    server.stub("getent", "exit 2")
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert not [c for c in server.commands if any(word in c for word in _DESTRUCTIVE)]
    assert "home directory" in out


def test_no_dango_user_means_no_home_to_check(tmp_path: Path) -> None:
    server = _Server(tmp_path, f"{_home(tmp_path)}/shared")
    server.stub("id", "exit 1")
    result, cloud_yml = _destroy(server, tmp_path)
    assert result.exit_code == 0, result.output
    assert not cloud_yml.exists()


def test_mounts_elsewhere_do_not_stop_destroy(tmp_path: Path) -> None:
    home = _home(tmp_path)
    elsewhere = ("/srv", "/srv/dango-other", os.path.dirname(home), f"{home}x", "/mnt/data")
    server = _Server(tmp_path, *elsewhere)
    result, cloud_yml = _destroy(server, tmp_path)
    assert result.exit_code == 0, result.output
    assert "BYOS deployment destroyed" in result.output
    assert not cloud_yml.exists()
    # Each recursive delete is immediately preceded by a mount check.
    rm = server.commands.index("rm -rf /srv/dango")
    userdel = next(i for i, c in enumerate(server.commands) if "userdel -r dango" in c)
    assert server.commands[rm - 1] == "MOUNT-CHECK"
    assert server.commands[userdel - 1] == "MOUNT-CHECK"
    assert server.commands[0] == "MOUNT-CHECK"


def test_destroy_can_be_run_again_after_unmounting(tmp_path: Path) -> None:
    server = _Server(tmp_path, "/srv/dango/project/data")
    first, _ = _destroy(server, tmp_path)
    assert first.exit_code != 0
    server.mount()
    second, cloud_yml = _destroy(server, tmp_path)
    assert second.exit_code == 0, second.output
    assert server.ran("rm -rf /srv/dango")
    assert not cloud_yml.exists()


def test_a_mount_appearing_during_the_docker_teardown_keeps_the_files(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    server.mount_after = ("docker compose", "/srv/dango/late")
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert not server.ran("rm -rf /srv/dango") and not server.ran("userdel")
    assert "'/srv/dango/late'" in out
    assert "Docker teardown" in out and "Nothing under /srv/dango was deleted" in out
    assert "Nothing on the server was stopped" not in out


def test_a_mount_appearing_before_userdel_keeps_the_user(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    home = _home(tmp_path)
    server.mount_after = ("rm -rf /srv/dango", f"{home}/late")
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert not server.ran("userdel") and not server.ran("Caddyfile")
    assert f"'{home}/late'" in out
    assert "/srv/dango was removed" in out


@pytest.mark.parametrize(("step", "code"), [("rm -rf /srv/dango", 1), ("userdel -r dango", 8)])
def test_a_failed_delete_is_not_reported_as_destroyed(tmp_path: Path, step: str, code: int) -> None:
    server = _Server(tmp_path)
    server.fail = {step: code}
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert f"exit {code}" in out
    assert not server.ran("Caddyfile")


@pytest.mark.parametrize("step", ["systemctl stop", "docker compose", "rm -rf /srv/dango"])
def test_a_lost_connection_is_not_reported_as_destroyed(tmp_path: Path, step: str) -> None:
    server = _Server(tmp_path)
    server.raise_on = step
    result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert "connection lost" in out


def test_an_unreachable_server_keeps_the_local_config(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    with patch.object(server, "connect", side_effect=OSError("no route")):
        result, cloud_yml = _destroy(server, tmp_path)
    out = _assert_incomplete(result, cloud_yml)
    assert "no route" in out and "no longer exists" in out


def test_a_missing_ssh_key_keeps_the_local_config(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    result, cloud_yml = _destroy(server, tmp_path, key_exists=False)
    out = _assert_incomplete(result, cloud_yml)
    assert not server.commands
    assert "SSH key not found" in out and "no longer exists" in out


def test_the_shared_check_names_the_mount_points_in_plain_ascii(tmp_path: Path) -> None:
    table = tmp_path / "mountinfo"
    top = str(tmp_path.resolve() / "dir")
    table.write_text(
        _line("/") + _line(f"{top}/b\\012c") + _line(f"{top}/é") + _line(f"{top}x"),
        encoding="utf-8",
    )
    reason = restore_rename.kept_reason(f"{top}/", str(table))
    assert reason is not None
    assert reason.isascii() and "\n" not in reason
    assert "/dir/b\\nc'" in reason and "/dir/\\xe9'" in reason
    assert "dirx" not in reason
