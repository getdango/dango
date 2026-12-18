"""tests/unit/test_server_restore_vs_sync.py

A server restore and a sync on the server never run at once.
"""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from dango.exceptions import CloudProvisioningError
from dango.ingestion.source_lock import source_sync_lock
from dango.platform.cloud import backup
from dango.platform.cloud.backup_restore_checks import (
    RESTORE_WARNING_PREFIX,
    spaces_restore_script,
)
from dango.platform.cloud.ssh import CommandResult, SSHManager
from tests.factories.backup_shell import ShellSSH, run_spaces_restore
from tests.factories.sync_holder import syncing_elsewhere, wait_for

pytestmark = pytest.mark.unit

NAME = "ev"
TOP = "backup-20260101-000000"
STATE = ".dlt/pipelines/ev/state.json"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def server(tmp_path: Path) -> tuple[Path, Path]:
    """(project, archive): a server project holding newer files than the archive."""
    project = tmp_path / "project"
    _write(project / "data" / "warehouse.duckdb", "newer")
    _write(project / STATE, "newer cursor")
    _write(
        project / ".dango" / "sources.yml",
        "version: '1.0'\nsources:\n- name: ev\n  type: chess\n",
    )
    _write(tmp_path / TOP / "data" / "warehouse.duckdb", "restored")
    _write(tmp_path / TOP / "manifest.json", "{}")
    archive = tmp_path / f"{TOP}.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(str(tmp_path / TOP), arcname=TOP)
    return project, archive


def _busy(project: Path, name: str = NAME) -> bool:
    """Whether a sync of *name* would be refused now."""
    with source_sync_lock(project, name) as refusal:
        return refusal is not None


def _free_within(project: Path, seconds: float = 30) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not _busy(project):
            return True
        time.sleep(0.1)
    return False


def _untouched(project: Path) -> None:
    assert (project / "data" / "warehouse.duckdb").read_text(encoding="utf-8") == "newer"
    assert (project / STATE).is_file()
    assert not list((project / ".dlt" / "pipelines").glob("*.pre-restore-*"))


@contextlib.contextmanager
def _patched(tmp_path: Path, project: Path, **hooks: Any) -> Iterator[SimpleNamespace]:
    names = ("create_backup", "stop_services", "start_services")
    mocks = {n: MagicMock(side_effect=hooks.get(n)) for n in names}
    mocks["create_backup"].return_value = MagicMock(archive_path="safety")
    with (
        patch.object(backup, "PROJECT_DIR", str(project)),
        patch.object(backup, "RESTORE_STAGING_ROOT", str(tmp_path / "root")),
        patch.object(backup, "create_backup", mocks["create_backup"]),
        patch.object(backup, "stop_services", mocks["stop_services"]),
        patch.object(backup, "start_services", mocks["start_services"]),
        patch.object(backup, "verify_health", return_value=True),
        patch.object(backup, "_get_metabase_volume_path", return_value=None),
        patch("dango.platform.cloud.runner_reapply.reapply"),
    ):
        yield SimpleNamespace(**mocks)


def _ssh_restore(ssh: ShellSSH, archive: Path) -> backup.RestoreResult:
    return backup.restore_from_archive(cast(Any, ssh), str(archive))


def _staging_left(tmp_path: Path) -> list[Path]:
    root = tmp_path / "root"
    return list(root.iterdir()) if root.exists() else []


# --- refusal ------------------------------------------------------------------------------------


def test_a_restore_over_ssh_is_refused_while_a_sync_runs(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, archive = server
    ssh = ShellSSH(tmp_path / "shim")
    with syncing_elsewhere(project, NAME), _patched(tmp_path, project) as mocks:
        with pytest.raises(CloudProvisioningError) as refused:
            _ssh_restore(ssh, archive)
    text = str(refused.value)
    assert "On the server: A sync of 'ev' is running (process " in text
    assert "Nothing was restored." in text
    for mock in (mocks.create_backup, mocks.stop_services, mocks.start_services):
        mock.assert_not_called()
    _untouched(project)
    assert not _staging_left(tmp_path)


def test_a_spaces_restore_is_refused_while_a_sync_runs(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, _archive = server
    events: list[str] = []
    with source_sync_lock(project, NAME):
        with pytest.raises(CloudProvisioningError, match="A sync of 'ev' is running"):
            run_spaces_restore(tmp_path, project, TOP, events=events)
    assert events == []  # nothing run, stopped or started
    assert not (tmp_path / "backups").exists()  # nothing downloaded
    _untouched(project)


def test_a_restore_refused_by_a_sync_arms_no_guard_and_clears_no_other_runs_guard(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    """Arming first clears every earlier guard (DISARM_ALL): a refused restore must not get there."""
    from dango.platform.cloud.service_guard import GUARD_PREFIX

    project, archive = server
    ssh = ShellSSH(tmp_path / "shim")
    with syncing_elsewhere(project, NAME), _patched(tmp_path, project):
        with pytest.raises(CloudProvisioningError, match="A sync of 'ev' is running"):
            _ssh_restore(ssh, archive)
    assert ssh.processes, "the locks were not asked for"
    assert not [c for c in ssh.commands if GUARD_PREFIX in c or "systemd-run" in c]


def test_a_removed_source_that_is_still_syncing_refuses_the_restore(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, archive = server
    with source_sync_lock(project, "gone"), _patched(tmp_path, project):
        with pytest.raises(CloudProvisioningError, match="A sync of 'gone'"):
            _ssh_restore(ShellSSH(tmp_path / "shim"), archive)
    _untouched(project)


# --- held until the copy ends, then released ----------------------------------------------------


class _Watching(ShellSSH):
    """Notes whether the source could be synced when each project copy ran."""

    def __init__(self, shim_dir: Path, project: Path) -> None:
        super().__init__(shim_dir)
        self.project = project
        self.seen: list[bool] = []

    def exec_command(self, command: str, timeout: int = 60, **kw: object) -> CommandResult:
        if "data/warehouse.duckdb" in command and " cp " in command:
            self.seen.append(_busy(self.project))
        return super().exec_command(command, timeout=timeout)


def test_the_sources_stay_locked_from_before_the_safety_backup_until_the_copy_ends(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, archive = server
    ssh = _Watching(tmp_path / "shim", project)
    seen: dict[str, bool] = {}

    def note(step: str) -> Callable[..., Any]:
        def hook(*_a: object, **_k: object) -> Any:
            seen[step] = _busy(project)
            return MagicMock(archive_path="safety")

        return hook

    steps = ("create_backup", "stop_services", "start_services")
    with _patched(tmp_path, project, **{step: note(step) for step in steps}):
        result = _ssh_restore(ssh, archive)
        assert not _busy(project)
    assert seen == {"create_backup": True, "stop_services": True, "start_services": False}
    assert ssh.seen == [True]
    assert (project / "data" / "warehouse.duckdb").read_text(encoding="utf-8") == "restored"
    assert not any("sync" in w.lower() and "lock" in w.lower() for w in result.warnings)
    assert [p.wait(0) for p in ssh.processes] == [True]  # no holder left running


@pytest.mark.parametrize(
    ("hooks", "error"),
    [
        ({"stop_services": backup.ComposeStopError("busy")}, backup.ComposeStopError),
        ({"stop_services": KeyboardInterrupt()}, KeyboardInterrupt),
        ({"create_backup": KeyboardInterrupt()}, KeyboardInterrupt),
        ({}, CloudProvisioningError),  # the copy fails
    ],
    ids=["compose-busy", "interrupted-at-stop", "interrupted-at-backup", "copy-fails"],
)
def test_every_failing_exit_releases_the_sources(
    tmp_path: Path, server: tuple[Path, Path], hooks: dict[str, Any], error: type[BaseException]
) -> None:
    project, archive = server
    ssh = ShellSSH(tmp_path / "shim", fail_cp_match=None if hooks else "data/.")
    with _patched(tmp_path, project, **hooks), pytest.raises(error):
        _ssh_restore(ssh, archive)
    assert not _busy(project)
    assert [p.wait(0) for p in ssh.processes] == [True]


@pytest.mark.parametrize("fired_after", ["create_backup", "stop_services"])
def test_a_guard_that_fired_before_the_copy_releases_the_sources(
    tmp_path: Path, server: tuple[Path, Path], fired_after: str
) -> None:
    """A paused client that wakes after the guard started the site stops at its next checkpoint;
    it must let the locks go, or syncs stay refused until its connection closes."""
    from dango.platform.cloud.service_guard import ServiceGuard, ServiceGuardFiredError

    project, archive = server
    ssh = ShellSSH(tmp_path / "shim")
    fired = {"now": False}

    def pause(*_a: object, **_k: object) -> Any:
        fired["now"] = True  # the guard fires while this step runs
        return MagicMock(archive_path="safety")

    with (
        _patched(tmp_path, project, **{fired_after: pause}) as mocks,
        patch.object(ServiceGuard, "_fired", lambda _self: fired["now"]),
        pytest.raises(ServiceGuardFiredError),
    ):
        _ssh_restore(ssh, archive)
    assert not _busy(project)
    assert [p.wait(0) for p in ssh.processes] == [True]  # no holder left running
    _untouched(project)
    mocks.start_services.assert_called_once()


def test_a_connection_dropped_during_the_copy_keeps_the_locks_until_the_copy_ends(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    """The copy on the server goes on without the client; so must the locks."""
    project, archive = server
    shim = tmp_path / "shim"
    ssh = ShellSSH(shim)
    copying, finish = tmp_path / "copying", tmp_path / "finish"
    real_cp = shim / "cp"
    shutil.move(real_cp, shim / "cp.real")
    real_cp.write_text(
        "#!/bin/sh\n"
        'case "$*" in *data/*)\n'
        f"  : > '{copying}'; i=0\n"
        f"  while [ ! -e '{finish}' ] && [ $i -lt 600 ]; do sleep 0.1; i=$((i+1)); done ;;\n"
        "esac\n"
        f"exec '{shim / 'cp.real'}' \"$@\"\n"
    )
    real_cp.chmod(0o755)
    failures: list[BaseException] = []

    def restore() -> None:
        try:
            _ssh_restore(ssh, archive)
        except BaseException as exc:  # reported by the main thread
            failures.append(exc)

    with _patched(tmp_path, project):
        thread = threading.Thread(target=restore)
        thread.start()
        try:
            wait_for(copying)
            assert ssh.processes, "no lock was taken"
            holder = ssh.processes[0]
            holder.close_stdin()  # what the server sees of a dropped connection
            assert not holder.wait(2), "the locks were given up while files were being copied"
            assert _busy(project)
            finish.write_text("go", encoding="utf-8")
            assert holder.wait(30)
        finally:
            finish.write_text("go", encoding="utf-8")
            thread.join(60)
    assert not failures
    assert not _busy(project)


def test_a_connection_dropped_between_steps_releases_the_locks(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, archive = server
    ssh = ShellSSH(tmp_path / "shim")
    freed: list[bool] = []

    def drop(*_a: object, **_k: object) -> None:
        ssh.processes[0].close_stdin()
        freed.append(_free_within(project))
        raise KeyboardInterrupt

    with _patched(tmp_path, project, stop_services=drop), pytest.raises(KeyboardInterrupt):
        _ssh_restore(ssh, archive)
    assert freed == [True]


def test_a_killed_holder_leaves_no_lock(tmp_path: Path, server: tuple[Path, Path]) -> None:
    """The operating system releases them, whatever ends the process."""
    from dango.platform.cloud.restore_source_locks import HOLDER_SCRIPT

    project, _archive = server
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER_SCRIPT, str(project)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={"PYTHONPATH": str(Path(backup.__file__).resolve().parents[3])},
        text=True,
    )
    try:
        assert holder.stdout is not None
        while "DANGO-LOCKS held" not in (line := holder.stdout.readline()):
            assert line, "the holder ended"
        assert _busy(project)
    finally:
        holder.kill()
        holder.wait(10)
    assert not _busy(project)


# --- the Spaces restore, which runs on the server -----------------------------------------------


def test_a_spaces_restore_holds_the_locks_until_the_copy_ends(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, _archive = server
    seen: dict[str, bool] = {}

    class Events(list[str]):
        def append(self, event: str) -> None:
            if event == "start":
                seen["start"] = _busy(project)
            elif event == "stop":
                seen["stop"] = _busy(project)
            elif " cp " in event and "/data/." in event:
                seen["copy"] = _busy(project)
            super().append(event)

    warnings: list[list[str]] = []
    run_spaces_restore(tmp_path, project, TOP, events=Events(), returned=warnings)
    assert seen == {"stop": True, "copy": True, "start": False}
    assert not any("sync locks" in w for w in warnings[0])
    assert (project / "data" / "warehouse.duckdb").read_text(encoding="utf-8") == "restored"


def test_a_failed_spaces_restore_releases_the_locks(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, _archive = server
    with pytest.raises(CloudProvisioningError):
        run_spaces_restore(tmp_path, project, TOP, fail_cp_match="data/.")
    assert not _busy(project)


def test_a_spaces_restore_refused_before_the_copy_releases_the_locks(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    """An archive that is refused, or a download that fails, after the locks were taken."""
    project, _archive = server
    (tmp_path / TOP / "linked").symlink_to("/etc/hostname")
    with pytest.raises(CloudProvisioningError, match="link"):
        run_spaces_restore(tmp_path, project, TOP)
    assert _free_within(project, 10)
    _untouched(project)


# --- a server that cannot lock: the restore still runs and says so ------------------------------


def test_an_older_server_without_sync_locks_is_still_restored_and_warned(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, archive = server
    older = tmp_path / "older"
    _write(older / "dango" / "__init__.py", "")
    _write(older / "dango" / "ingestion" / "__init__.py", "")
    ssh = ShellSSH(tmp_path / "shim")
    ssh.server_pythonpath = older
    with _patched(tmp_path, project):
        result = _ssh_restore(ssh, archive)
    assert (project / "data" / "warehouse.duckdb").read_text(encoding="utf-8") == "restored"
    assert any("server's Dango does not lock syncs" in w for w in result.warnings)
    assert not any(c.startswith("exec 9<") for c in ssh.commands)


def test_a_server_whose_interpreter_cannot_run_is_still_restored_and_warned(
    tmp_path: Path, server: tuple[Path, Path]
) -> None:
    project, archive = server
    broken = tmp_path / "broken"
    _write(broken / "dango" / "__init__.py", "raise RuntimeError('broken install')")
    ssh = ShellSSH(tmp_path / "shim")
    ssh.server_pythonpath = broken
    with _patched(tmp_path, project):
        result = _ssh_restore(ssh, archive)
    assert (project / "data" / "warehouse.duckdb").read_text(encoding="utf-8") == "restored"
    assert any("could not be checked" in w for w in result.warnings)


@pytest.mark.parametrize(
    ("install", "said"),
    [("", "does not lock syncs"), ("raise RuntimeError('broken install')", "could not be checked")],
    ids=["older-server", "broken-install"],
)
def test_a_spaces_restore_on_a_server_that_cannot_lock_says_so(
    tmp_path: Path, server: tuple[Path, Path], install: str, said: str
) -> None:
    project, _archive = server
    other = tmp_path / "other-install"
    _write(other / "dango" / "__init__.py", install)
    _write(other / "dango" / "ingestion" / "__init__.py", "")
    warnings: list[list[str]] = []
    run_spaces_restore(tmp_path, project, TOP, returned=warnings, holder_pythonpath=other)
    assert any(said in w for w in warnings[0])
    assert (project / "data" / "warehouse.duckdb").read_text(encoding="utf-8") == "restored"


@pytest.mark.parametrize("has_locks", [True, False])
def test_the_spaces_script_warns_when_the_server_does_not_lock_syncs(
    tmp_path: Path, has_locks: bool
) -> None:
    """The restore itself runs the server's own code, which an older server lacks the locks in."""
    dango = tmp_path / "dango"
    _write(dango / "__init__.py", "")
    _write(dango / "ingestion" / "__init__.py", "")
    if has_locks:
        _write(dango / "ingestion" / "source_lock.py", "")
    _write(dango / "platform" / "__init__.py", "")
    _write(dango / "platform" / "cloud" / "__init__.py", "")
    _write(
        dango / "platform" / "cloud" / "scheduled_backup.py",
        "def _load_spaces_config(): return {}\ndef restore_from_spaces(config, key): return []\n",
    )
    run = subprocess.run(
        [sys.executable, "-c", spaces_restore_script("backups/a.tar.gz")],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(tmp_path)},
        cwd=tmp_path,
        check=True,
    )
    warned = [x for x in run.stdout.splitlines() if x.startswith(RESTORE_WARNING_PREFIX)]
    assert bool(warned) is not has_locks, run.stdout
    if warned:
        assert "does not lock syncs" in warned[0]


# --- the SSH side of the holder -----------------------------------------------------------------


def test_start_command_returns_at_once_and_closes_the_remote_stdin() -> None:
    manager = SSHManager.__new__(SSHManager)
    client = MagicMock()
    stdin, stdout, stderr = MagicMock(), MagicMock(), MagicMock()
    stdout.readline.return_value = "line\n"
    client.exec_command.return_value = (stdin, stdout, stderr)
    manager._client = client
    manager.command_timeout = 30
    with patch.object(SSHManager, "_require_connected"):
        process = manager.start_command("sleep 60", timeout=7)
    client.exec_command.assert_called_once_with("sleep 60", timeout=7)
    assert process.readline() == "line\n"
    stdout.read.assert_not_called()  # does not wait for the command to end
    process.close_stdin()
    stdin.channel.shutdown_write.assert_called_once_with()
    stdin.channel.status_event.wait.return_value = False
    assert process.wait(3) is False
    stdin.channel.status_event.wait.assert_called_once_with(3)
    process.close()
    stdin.channel.close.assert_called_once_with()
