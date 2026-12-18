"""tests/unit/test_remote_repair_restore_copy.py

`dango remote repair` starts the site; a restore whose client stopped waiting may still be copying
files on the server (its copy holds a shared lock on its staging directory).  Repair checks that
lock without waiting and refuses while a copy holds it, so it never starts the services beside
files that are still being replaced.  The restore's own message names repair accordingly, and
promises an automatic start only when the restart guard is armed.
"""

from __future__ import annotations

import fnmatch
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from click.testing import CliRunner

from dango.exceptions import CloudProvisioningError, CloudSSHError
from dango.platform.cloud.ssh import CommandResult
from tests.factories import backup_shell
from tests.factories.server_restore_copy import (
    _SLOW_CP,
    _archive,
    _ClientGivesUp,
    _plain,
    _project,
    _server,
)

pytestmark = pytest.mark.unit


def _hold(directory: Path) -> subprocess.Popen[str]:
    """A process holding a shared lock on *directory*, as a running restore copy does."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
            "fcntl.flock(fd, fcntl.LOCK_SH)\n"
            "print('held', flush=True)\n"
            "time.sleep(30)\n",
            str(directory),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
    return holder


def test_the_busy_check_answers_without_waiting(tmp_path: Path) -> None:
    from dango.platform.cloud.service_guard import COPY_BUSY_EXIT, copy_busy_cmd

    pattern = f"{tmp_path}/dango-restor[e]-staging-*"
    env = backup_shell.shim_env(tmp_path / "shim")

    def check() -> int:
        return subprocess.run(
            ["/bin/sh", "-c", copy_busy_cmd(pattern)], env=env, timeout=20
        ).returncode

    assert check() == 0  # no staging directory
    staging = tmp_path / "dango-restore-staging-abc"
    staging.mkdir()
    assert check() == 0  # a leftover nobody holds
    holder = _hold(staging)
    try:
        assert check() == COPY_BUSY_EXIT
    finally:
        holder.kill()
        holder.wait()
    assert check() == 0


def _repair(answer: CommandResult) -> tuple[object, MagicMock]:
    from dango.cli.commands.remote_repair import remote_repair
    from dango.platform.cloud.service_guard import STAGING_PATTERN, copy_busy_cmd

    busy = copy_busy_cmd(STAGING_PATTERN)
    ssh = MagicMock()
    ssh.exec_command.side_effect = lambda command, **_kw: (
        answer if command == busy else CommandResult(stdout="", stderr="", exit_code=0)
    )
    with (
        patch(
            "dango.cli.commands.remote_mgmt._load_cloud_config_with_ip",
            return_value=(MagicMock(droplet_ip="203.0.113.5"), Path("/x")),
        ),
        patch("dango.cli.commands.remote_mgmt._make_ssh_manager", return_value=ssh),
        patch("dango.platform.cloud.backup.get_remote_compose_project_name", return_value="p"),
        patch("dango.platform.cloud.backup.helper_branch_active", return_value=False),
    ):
        result = CliRunner().invoke(remote_repair, [], obj={})
    return result, ssh


def _starts(ssh: MagicMock) -> list[str]:
    commands = [c.args[0] for c in ssh.exec_command.call_args_list]
    return [c for c in commands if "systemctl restart" in c or " start " in f" {c} "]


@pytest.mark.parametrize(
    "answer",
    [
        CommandResult(stdout="", stderr="", exit_code=75),  # a copy holds staging
        CommandResult(stdout="", stderr="flock: not found", exit_code=127),  # cannot tell
    ],
)
def test_repair_starts_nothing_while_a_restore_copy_may_run(answer: CommandResult) -> None:
    result, ssh = _repair(answer)
    out = _plain(getattr(result, "output", ""))
    assert getattr(result, "exit_code", 0) != 0
    assert not _starts(ssh), _starts(ssh)
    assert "restore" in out.lower(), out


def test_repair_goes_on_when_no_copy_holds_staging() -> None:
    result, ssh = _repair(CommandResult(stdout="", stderr="", exit_code=0))
    assert getattr(result, "exit_code", 1) == 0, getattr(result, "output", "")
    assert any("systemctl restart dango-web" in c for c in _starts(ssh))


def test_the_guard_pattern_matches_the_real_staging_directory() -> None:
    """The guard and repair look where the restore stages its files."""
    from dango.platform.cloud import backup
    from dango.platform.cloud.service_guard import STAGING_PATTERN

    real = f"{backup.RESTORE_STAGING_ROOT}/{backup.RESTORE_STAGING_PREFIX}-{uuid.uuid4().hex}"
    assert fnmatch.fnmatchcase(real, STAGING_PATTERN)
    assert not fnmatch.fnmatchcase(
        f"{backup.RESTORE_STAGING_ROOT}/dango-restore-kept-{uuid.uuid4().hex}", STAGING_PATTERN
    )


class _InterruptedWait(_ClientGivesUp):
    def exec_command(self, command: str, timeout: int = 60, **kwargs: object) -> CommandResult:
        if " -w " in command and "flock -x" in command:
            raise CloudSSHError("SSH channel error: connection lost")
        return super().exec_command(command, timeout=timeout, **kwargs)


@pytest.mark.parametrize("armed", [True, False])
def test_the_left_stopped_note_promises_a_restart_only_with_an_armed_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, armed: bool
) -> None:
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _SLOW_CP)
    project = _project(tmp_path)
    ssh = _InterruptedWait(tmp_path / "shim")
    try:
        with (
            _server(tmp_path, project),
            patch("dango.platform.cloud.runner_reapply.reapply"),
            patch(
                "dango.platform.cloud.service_guard.ServiceGuard.armed",
                new_callable=PropertyMock,
                return_value=armed,
            ),
            pytest.raises(CloudProvisioningError) as raised,
        ):
            restore_from_archive(ssh, str(_archive(tmp_path)))
    finally:
        for process in ssh.running:
            process.wait(timeout=60)
    message = _plain(str(raised.value))
    assert "`dango remote repair`" in message and "refuses" in message, message
    assert ("starts it again once the copy has ended" in message) is armed, message
