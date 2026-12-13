"""tests/unit/test_server_restore_long_copies.py

Long server copies and a client that stops waiting for one.

The SSH command timeout limits how long stdout may stay silent, so the long server commands of a
backup and a restore print a line now and then (``ssh_streams.keepalive``): a large copy is not
mistaken for a dead connection, and a Spaces restore's copies on the server have no time cap.  When
the client stops waiting anyway (Ctrl-C, a lost connection), it waits for the copy's lock on
staging before it re-applies permissions and starts the services, since those would otherwise run
beside files still being replaced.
"""

from __future__ import annotations

import os
import select
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dango.exceptions import CloudProvisioningError, CloudSSHError
from dango.platform.cloud.ssh import CommandResult
from tests.factories import backup_shell
from tests.factories.backup_shell import ShellSSH, run_spaces_restore
from tests.factories.server_restore_copy import (
    _PARTIAL_CP,
    _SLOW_CP,
    _TOP,
    _archive,
    _ClientGivesUp,
    _plain,
    _project,
    _server,
    _spaces_content,
    _warehouse_value,
)

pytestmark = pytest.mark.unit

_B = "dango.platform.cloud.backup"
#: Seconds of stdout silence after which the test "client" gives up (the real one: 300 or more).
_SILENCE = 1.0

#: ``cp`` that takes 2 s whenever an argument contains SLOW_CP_MATCH.
_SLOW_MATCH_CP = """#!/bin/sh
for a; do case "$a" in *"$SLOW_CP_MATCH"*) sleep 2; break ;; esac; done
exec /bin/cp "$@"
"""


@pytest.fixture
def disk_fills_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every ``cp`` of the file named in ``PARTIAL_CP_NAME`` keeps 4 KiB and fails (full disk)."""
    monkeypatch.setattr(backup_shell, "_CP_SHIM", _PARTIAL_CP)
    yield


@pytest.fixture
def fast_keepalive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dango.platform.cloud.ssh_streams.KEEPALIVE_SECONDS", 0.2)


class _SilenceLimitedSSH(ShellSSH):
    """Like ``SSHManager``: a command given 300 s or more fails once its stdout has been silent
    for ``_SILENCE`` seconds (the scaled-down read timeout); the server's shell carries on."""

    def __init__(self, shim: Path) -> None:
        super().__init__(shim)
        self.running: list[subprocess.Popen[bytes]] = []

    def exec_command(self, command: str, timeout: int = 60, **kwargs: object) -> CommandResult:
        if timeout < 300:
            return super().exec_command(command, timeout=timeout, **kwargs)
        self.commands.append(command)
        err = self.shim_dir / f"stderr-{uuid.uuid4().hex}"
        with err.open("wb") as err_file:
            proc = subprocess.Popen(
                ["bash", "-c", command], stdout=subprocess.PIPE, stderr=err_file, env=self._env
            )
        assert proc.stdout is not None
        out = bytearray()
        while True:
            if not select.select([proc.stdout], [], [], _SILENCE)[0]:
                self.running.append(proc)
                raise CloudSSHError("SSH channel error: timed out")
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            out += chunk
        proc.wait()
        return CommandResult(
            stdout=out.decode(), stderr=err.read_text(), exit_code=proc.returncode or 0
        )


def _finish(processes: list[subprocess.Popen[str]] | list[subprocess.Popen[bytes]]) -> None:
    for process in processes:
        process.wait(timeout=60)


# --- keepalive ------------------------------------------------------------------------------


def test_keepalive_prints_while_the_command_runs_and_keeps_its_exit_status(
    fast_keepalive: None,
) -> None:
    from dango.platform.cloud.ssh_streams import keepalive

    started = time.monotonic()
    done = subprocess.run(
        ["bash", "-c", keepalive("sleep 1; echo done; exit 7")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 7
    assert done.stdout.count("\n") >= 3, repr(done.stdout)  # several lines while it slept
    assert done.stdout.strip() == "done"  # the lines are blank: parsed output is unchanged
    assert time.monotonic() - started < 3, "the printer outlived the command"


def test_keepalive_ends_with_the_command(fast_keepalive: None) -> None:
    """Nothing keeps the output open (the client waits for its end) once the command is over."""
    from dango.platform.cloud.ssh_streams import KEEPALIVE_SECONDS, keepalive

    started = time.monotonic()
    done = subprocess.run(
        ["bash", "-c", keepalive("true")], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0
    assert time.monotonic() - started < KEEPALIVE_SECONDS + 1


def test_a_fired_guard_is_still_the_first_line(tmp_path: Path) -> None:
    from dango.platform.cloud.service_guard import FIRED_WORD, ServiceGuard, fired_in
    from dango.platform.cloud.ssh_streams import keepalive

    guard = ServiceGuard(MagicMock(), [])
    guard.marker = str(tmp_path / "fired")
    (tmp_path / "fired").touch()
    done = subprocess.run(
        ["bash", "-c", guard.guarded(keepalive("echo copied"))], capture_output=True, text=True
    )
    assert fired_in(CommandResult(stdout=done.stdout, stderr="", exit_code=done.returncode))
    assert FIRED_WORD in done.stdout and "copied" not in done.stdout


# --- case 1: long copies are not mistaken for a dead connection -------------------------------


def test_a_warehouse_copy_longer_than_the_read_timeout_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_keepalive: None
) -> None:
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _SLOW_CP)
    project = _project(tmp_path)
    ssh = _SilenceLimitedSSH(tmp_path / "shim")
    try:
        with _server(tmp_path, project):
            restore_from_archive(ssh, str(_archive(tmp_path)))
    finally:
        _finish(ssh.running)
    assert _warehouse_value(project) == ["archive"]


@contextmanager
def _backup_env(tmp_path: Path, project: Path) -> Iterator[Path]:
    backups = tmp_path / "deploy-backups"
    with (
        patch(f"{_B}.PROJECT_DIR", str(project)),
        patch(f"{_B}.BACKUP_DIR", str(backups)),
        patch(f"{_B}.BACKUP_STAGING_ROOT", str(tmp_path)),
        patch(f"{_B}._check_disk_space"),
        patch(f"{_B}.stop_services"),
        patch(f"{_B}.start_services"),
        patch(f"{_B}._checkpoint_duckdb", return_value=True),
        patch(f"{_B}._checkpoint_auth_db", return_value=True),
        patch(f"{_B}._get_metabase_volume_path", return_value=None),
    ):
        yield backups


def test_a_backup_copy_longer_than_the_read_timeout_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_keepalive: None
) -> None:
    """The safety backup's copy too: a timeout there makes the restore go on without it."""
    from dango.platform.cloud.backup import create_backup

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _SLOW_MATCH_CP)
    monkeypatch.setenv("SLOW_CP_MATCH", "/project/data")  # data/ is copied as a directory
    project = tmp_path / "project"
    (project / "data").mkdir(parents=True)
    (project / "data" / "warehouse.duckdb").write_bytes(b"duck")
    ssh = _SilenceLimitedSSH(tmp_path / "shim")
    try:
        with _backup_env(tmp_path, project) as backups:
            result = create_backup(ssh)
    finally:
        _finish(ssh.running)
    assert Path(result.archive_path).exists()
    assert list(backups.glob("*.tar.gz"))


def test_every_long_server_command_prints_while_it_runs(tmp_path: Path) -> None:
    """Each command given 300 s or more (copies, archive, Metabase copy) is a keepalive one."""
    from dango.platform.cloud.backup import create_backup, restore_from_archive
    from dango.platform.cloud.ssh_streams import keepalive

    head = keepalive("COMMAND").split("COMMAND")[0]
    seen: list[tuple[str, int]] = []

    class _Recording(ShellSSH):
        def exec_command(self, command: str, timeout: int = 60, **kw: object) -> CommandResult:
            seen.append((command, timeout))
            return super().exec_command(command, timeout=timeout, **kw)

    project = _project(tmp_path)
    volume = tmp_path / "volume"
    volume.mkdir()
    with (
        _backup_env(tmp_path, project),
        patch(f"{_B}._get_metabase_volume_path", return_value=str(volume)),
    ):
        create_backup(_Recording(tmp_path / "shim"))
    archive = _archive(tmp_path, metabase=True)
    with (
        _server(tmp_path, project),
        patch(f"{_B}._get_metabase_volume_path", return_value=str(volume)),
    ):
        restore_from_archive(_Recording(tmp_path / "shim"), str(archive))
    long = [command for command, timeout in seen if timeout >= 300]
    assert len(long) >= 4, long  # backup copy + archive, restore copy + Metabase copy
    assert all(head in command for command in long), [c[:80] for c in long if head not in c]


def test_the_spaces_restore_from_the_client_prints_while_it_runs() -> None:
    """The client gives the whole server-side Spaces restore 900 s of silence."""
    from click.testing import CliRunner

    from dango.cli.commands import remote_backup
    from dango.platform.cloud.ssh_streams import keepalive

    head = keepalive("COMMAND").split("COMMAND")[0]
    ssh = MagicMock()
    ssh.exec_command.return_value = CommandResult(stdout="", stderr="", exit_code=0)
    with (
        patch.object(
            remote_backup, "_load_cloud_config_with_ssh_or_fail", return_value=(MagicMock(), ssh)
        ),
        patch.object(remote_backup.backup_notices, "print_secrets_reminder"),
        patch.object(remote_backup, "_print_post_restore_credential_guidance"),
    ):
        CliRunner().invoke(
            remote_backup.backup_restore, ["backup-20260101-000000.tar.gz", "--yes"], obj={}
        )
    restore = [c for c in ssh.exec_command.call_args_list if "restore_from_spaces" in c.args[0]]
    assert restore, ssh.exec_command.call_args_list
    assert head in restore[0].args[0]


def test_the_spaces_restore_copies_have_no_time_cap(tmp_path: Path) -> None:
    """On the server, a Spaces restore's copy steps run until they end (no 120 s cap)."""
    project = _project(tmp_path)
    _spaces_content(tmp_path)
    timeouts: list[tuple[str, object]] = []
    run_spaces_restore(tmp_path, project, _TOP, timeouts=timeouts)
    copies = [
        (c, t)
        for c, t in timeouts
        if ".restore-tmp" in c
        or " cp " in f" {c}"
        or c.split()[:1] == ["tar"]
        or c.startswith("chown -R")
    ]
    assert copies, timeouts
    assert all(t is None for _c, t in copies), [(c[:60], t) for c, t in copies if t is not None]


# --- case 2: a client that stopped waiting starts nothing under a running copy -----------------


def test_services_start_only_once_a_copy_the_client_gave_up_on_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _SLOW_CP)
    monkeypatch.setattr(f"{_B}.COPY_WAIT_SECONDS", 1)
    project = _project(tmp_path)
    ssh = _ClientGivesUp(tmp_path / "shim")
    at_start: list[tuple[bool, list[str]]] = []
    at_reapply: list[bool] = []

    # "Running" is the copy's lock on staging, not its shell's process: keepalive's outer shell
    # lives on for a moment after the copy's subshell let go of the lock.
    def started(*_a: object, **_k: object) -> None:
        at_start.append((ssh.copy_running(), _warehouse_value(project)))

    try:
        with (
            _server(tmp_path, project) as start,
            patch(
                "dango.platform.cloud.runner_reapply.reapply",
                side_effect=lambda *_a: at_reapply.append(ssh.copy_running()),
            ),
            pytest.raises(CloudProvisioningError) as raised,
        ):
            start.side_effect = started
            restore_from_archive(ssh, str(_archive(tmp_path)))
    finally:
        ssh.close()
        _finish(ssh.running)
    assert at_start == [(False, ["archive"])], "the site was started beside a running copy"
    assert at_reapply and not any(at_reapply), "permissions were re-applied under a running copy"
    message = _plain(str(raised.value))
    assert "still be finishing" not in message, message
    assert "waited for that copy to end" in message, message


class _InterruptedWait(_ClientGivesUp):
    """Gives up on the copy, then the wait for it is cut short too."""

    def __init__(self, shim: Path, error: BaseException) -> None:
        super().__init__(shim)
        self.error = error

    def exec_command(self, command: str, timeout: int = 60, **kwargs: object) -> CommandResult:
        if " -w " in command and "flock -x" in command:
            raise self.error
        return super().exec_command(command, timeout=timeout, **kwargs)


@pytest.mark.parametrize(
    "error", [KeyboardInterrupt(), CloudSSHError("SSH channel error: connection lost")]
)
def test_a_wait_cut_short_leaves_the_site_stopped_and_says_how_to_start_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """A second Ctrl-C (or a lost connection) during the wait: nothing is started beside the
    copy; the restart guard stays armed and the message names the command that starts the site."""
    from dango.platform.cloud.backup import restore_from_archive
    from dango.platform.cloud.service_guard import DISARM_ALL

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _SLOW_CP)
    project = _project(tmp_path)
    ssh = _InterruptedWait(tmp_path / "shim", error)
    reapplied: list[int] = []
    try:
        with (
            _server(tmp_path, project) as start,
            patch(
                "dango.platform.cloud.runner_reapply.reapply",
                side_effect=lambda *_a: reapplied.append(1),
            ),
            pytest.raises(CloudProvisioningError) as raised,
        ):
            restore_from_archive(ssh, str(_archive(tmp_path)))
    finally:
        _finish(ssh.running)
    assert not start.called, "the site was started while the copy may still run"
    assert not reapplied
    assert not any(c.startswith(f"{DISARM_ALL}; rm -f") for c in ssh.commands), "guard disarmed"
    message = _plain(str(raised.value))
    assert "left stopped" in message and "`dango remote repair`" in message, message
