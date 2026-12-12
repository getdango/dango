"""tests/unit/test_deploy_lock_own_stale.py

A deploy lock left by a dead push from this same computer is taken over without --force.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.exceptions import CloudProvisioningError
from dango.platform.cloud.deployer import push_deploy
from dango.utils.process import get_process_start_time
from tests.factories.interruption_fakes import (
    ConnectionLost,
    EventRecorder,
    FakeServer,
    Killed,
    distinct_backup_names,
)
from tests.unit.test_interruption_matrix_push_deploy import _fake_sync

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("rsync_available")]


@pytest.fixture(autouse=True)
def _edges() -> Iterator[None]:
    with (
        distinct_backup_names(),
        patch("dango.platform.cloud.file_sync.sync_project_files", side_effect=_fake_sync),
        patch("dango.platform.cloud.runtime_ownership.venv_trust_findings", return_value=[]),
    ):
        yield


def _deploy(server: FakeServer, root: Path, recorder: Any = None, **kwargs: Any) -> Any:
    return push_deploy(
        cast(Any, server), root, "203.0.113.7", on_progress=recorder or EventRecorder(), **kwargs
    )


def _dead_push(server: FakeServer, root: Path) -> None:
    """A push whose client dies with its connection after the files started copying."""
    with pytest.raises((Killed, ConnectionLost)):
        _deploy(server, root, EventRecorder(kill_at=("sync_files", "running"), drop=server))
    server.reconnect()
    assert server.lock is not None and server.build_pending


def _ended_process() -> tuple[int, float]:
    """PID and start time of a process that has exited."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        started = get_process_start_time(child.pid)
        assert started is not None
    finally:
        child.kill()
        child.wait()
    return child.pid, started


def _lock(server: FakeServer) -> dict[str, Any]:
    assert server.lock is not None
    return cast(dict[str, Any], json.loads(server.lock))


def _with_ended_client(server: FakeServer) -> None:
    pid, started = _ended_process()
    data = _lock(server)
    assert "client_pid" in data, "the lock does not record which local process holds it"
    data["client_pid"], data["client_started"] = pid, started
    server.lock = json.dumps(data)


def test_the_lock_records_the_local_process_and_computer(tmp_path: Path) -> None:
    server = FakeServer()
    _dead_push(server, tmp_path)
    data = _lock(server)
    assert data["client_pid"] > 0
    assert isinstance(data["client_started"], float)
    assert isinstance(data["client_host"], str) and data["client_host"]


def test_a_dead_push_from_this_computer_is_taken_over_without_force(tmp_path: Path) -> None:
    server = FakeServer()
    _dead_push(server, tmp_path)
    _with_ended_client(server)

    result = _deploy(server, tmp_path)

    assert server.lock is None
    assert server.web_active
    assert not server.build_pending
    assert any("earlier push from this computer did not finish" in w for w in result.warnings)
    assert result.models_rebuilt == ["(full rebuild — an earlier push did not finish)"]
    assert server.journal_records()[-1]["success"] is True


def test_a_push_from_this_computer_that_is_still_running_is_not_taken_over(
    tmp_path: Path,
) -> None:
    """Same computer, process still alive (here: this test process): another terminal's push."""
    server = FakeServer()
    _dead_push(server, tmp_path)
    held = server.lock
    with pytest.raises(CloudProvisioningError, match="Deploy lock held") as info:
        _deploy(server, tmp_path)
    assert "still running" in str(info.value)
    assert server.lock == held


def test_a_dead_push_whose_server_step_still_runs_is_not_taken_over(tmp_path: Path) -> None:
    """The client died, but a command it started (say a long dbt run) still runs on the server."""
    server = FakeServer()
    _dead_push(server, tmp_path)
    _with_ended_client(server)
    held = server.lock
    server.busy_step = True
    with pytest.raises(CloudProvisioningError, match="Deploy lock held") as info:
        _deploy(server, tmp_path)
    text = " ".join(str(info.value).split())
    assert "still running on the server" in text
    assert "rollback" not in text
    assert server.lock == held

    server.busy_step = False  # the step ended: now the lock is taken over
    result = _deploy(server, tmp_path)
    assert server.lock is None
    assert any("earlier push from this computer did not finish" in w for w in result.warnings)


def test_a_push_that_windows_reports_ended_is_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """psutil on Windows can still list a push process that has ended (same PID and start
    time); Windows' own answer that it has ended counts, so the lock is taken over."""
    from dango.utils import process

    server = FakeServer()
    _dead_push(server, tmp_path)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        data = _lock(server)
        data["client_pid"], data["client_started"] = child.pid, get_process_start_time(child.pid)
        server.lock = json.dumps(data)
        monkeypatch.setattr(process, "_ended_but_listed", lambda pid: pid == child.pid)

        result = _deploy(server, tmp_path)
    finally:
        child.kill()
        child.wait()

    assert server.lock is None
    assert any("earlier push from this computer did not finish" in w for w in result.warnings)


def test_a_reused_process_id_counts_as_an_ended_push(tmp_path: Path) -> None:
    """The recorded PID is alive, but it started at another time: a different process has it."""
    import os

    server = FakeServer()
    _dead_push(server, tmp_path)
    data = _lock(server)
    started = get_process_start_time(os.getpid())
    assert started is not None
    data["client_pid"], data["client_started"] = os.getpid(), started - 100.0
    server.lock = json.dumps(data)

    result = _deploy(server, tmp_path)

    assert server.lock is None
    assert any("earlier push from this computer did not finish" in w for w in result.warnings)


def test_a_lock_from_another_computer_is_still_refused(tmp_path: Path) -> None:
    server = FakeServer()
    _dead_push(server, tmp_path)
    _with_ended_client(server)
    data = _lock(server)
    data["client_host"] = "0" * 16
    server.lock = held = json.dumps(data)
    with pytest.raises(CloudProvisioningError, match="Deploy lock held") as info:
        _deploy(server, tmp_path)
    assert "dango remote status" in str(info.value)
    assert server.lock == held


def test_a_lock_under_another_user_name_is_still_refused(tmp_path: Path) -> None:
    server = FakeServer()
    _dead_push(server, tmp_path)
    _with_ended_client(server)
    data = _lock(server)
    data["deployer"] = "someone-else@" + data["deployer"].split("@", 1)[1]
    server.lock = held = json.dumps(data)
    with pytest.raises(CloudProvisioningError, match="Deploy lock held"):
        _deploy(server, tmp_path)
    assert server.lock == held


def test_a_lock_written_by_an_older_client_is_still_refused(tmp_path: Path) -> None:
    """No process record: nothing proves the holder has ended."""
    server = FakeServer()
    _dead_push(server, tmp_path)
    data = {k: v for k, v in _lock(server).items() if not k.startswith("client_")}
    server.lock = held = json.dumps(data)
    with pytest.raises(CloudProvisioningError, match="Deploy lock held"):
        _deploy(server, tmp_path)
    assert server.lock == held


@pytest.mark.parametrize("field", ["client_pid", "client_started"])
@pytest.mark.parametrize("value", [None, "12", True, -1, 0])
def test_a_malformed_process_record_is_still_refused(
    tmp_path: Path, field: str, value: object
) -> None:
    server = FakeServer()
    _dead_push(server, tmp_path)
    _with_ended_client(server)
    data = _lock(server)
    data[field] = value
    server.lock = held = json.dumps(data)
    with pytest.raises(CloudProvisioningError, match="Deploy lock held"):
        _deploy(server, tmp_path)
    assert server.lock == held


# ---- what `dango remote push` prints when the lock refuses -------------------------------


def _cli_push(tmp_path: Path, error: Exception) -> Any:
    from unittest.mock import MagicMock

    from dango.cli.commands.remote import remote

    cfg = MagicMock(droplet_ip="203.0.113.7", ssh_key_path="k", deploy_branch=None)
    with (
        patch("dango.cli.commands.remote._require_cloud_deployment", return_value=(cfg, tmp_path)),
        patch("dango.cli.commands.remote._connect_ssh", return_value=MagicMock()),
        patch("dango.utils.git_info.collect_git_info", return_value=MagicMock(is_git_repo=False)),
        patch("dango.platform.cloud.deployer.push_deploy", side_effect=error),
    ):
        return CliRunner().invoke(remote, ["push", "--yes"], obj={"project_root": tmp_path})


def test_a_lock_refusal_does_not_send_the_user_to_rollback(tmp_path: Path) -> None:
    from dango.platform.cloud.deployer import DeployLockHeldError

    result = _cli_push(tmp_path, DeployLockHeldError("Deploy lock held by a@b (started x)."))
    assert result.exit_code == 1, result.output
    assert "Deploy lock held" in result.output
    assert "rollback" not in result.output


def test_other_push_failures_still_mention_rollback(tmp_path: Path) -> None:
    result = _cli_push(tmp_path, CloudProvisioningError("dbt compile failed: boom"))
    assert result.exit_code == 1, result.output
    assert "dango remote rollback" in result.output


def test_mcp_push_lock_refusal_does_not_send_the_agent_to_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Load `remote` first, as the CLI does: imported on its own, remote_mgmt hits an import cycle.
    importlib.import_module("dango.cli.commands.remote")
    from dango.cli.commands import mcp_remote
    from dango.platform.cloud.deployer import DeployLockHeldError
    from tests.unit.test_mcp_remote import CFG, FakeSSH, _git

    monkeypatch.setattr(mcp_remote, "_get_project_root", lambda: tmp_path)
    monkeypatch.setattr(mcp_remote, "_cloud", lambda _r: CFG)
    with (
        patch("dango.platform.cloud.ssh.SSHManager", side_effect=lambda **_k: FakeSSH()),
        patch("dango.utils.git_info.collect_git_info", return_value=_git()),
        patch(
            "dango.platform.cloud.deployer.push_deploy",
            side_effect=DeployLockHeldError("Deploy lock held by a@b (started x)."),
        ),
    ):
        out = mcp_remote.remote_push(dry_run=False, confirm=True)
    assert "Deploy lock held" in out["error"]
    assert "rollback" not in out["error"]
