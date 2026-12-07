"""tests/unit/test_remote_status_site_stopped.py

`remote status` says plainly when the site is stopped and which one command starts it again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.cli.commands.remote import remote
from dango.platform.cloud.server_status import ServerStatus, ServiceInfo, _get_services
from dango.platform.cloud.ssh import CommandResult
from tests.unit.test_remote_management_cli import _make_loader

pytestmark = pytest.mark.unit


def _ssh(guard_pending: bool) -> Any:
    def answer(command: str, timeout: int | None = None) -> CommandResult:
        if "dango-service-guard" in command and "list-units" in command:
            return CommandResult(stdout="", stderr="", exit_code=0 if guard_pending else 1)
        return CommandResult(stdout="", stderr="", exit_code=0)

    ssh = MagicMock()
    ssh.exec_command.side_effect = answer
    return ssh


def _run_status(tmp_path: Path, web: str, *, guard_pending: bool = False) -> Any:
    services = [
        ServiceInfo(name="dango-web", status=web),
        ServiceInfo(name="caddy", status="active"),
        ServiceInfo(name="metabase", status="stopped" if web != "active" else "running"),
    ]
    status = ServerStatus(dango_version="1.0.15", docker_access="helper", services=services)
    with (
        patch("dango.cli.utils.require_project_context", return_value=tmp_path),
        patch("dango.config.loader.ConfigLoader", return_value=_make_loader()),
        patch("dango.platform.cloud.ssh.SSHManager", return_value=_ssh(guard_pending)),
        patch("dango.platform.cloud.server_status.collect_server_status", return_value=status),
        patch("dango.platform.cloud.server_status.check_latest_pypi_version", return_value=None),
        patch("dango.platform.cloud.server_status.local_client_version", return_value="1.0.15"),
    ):
        return CliRunner().invoke(remote, ["status"], obj={"project_root": tmp_path})


def _flat(output: str) -> str:
    return " ".join(output.split())


@pytest.mark.parametrize("web", ["inactive", "failed"])
def test_a_stopped_site_is_named_with_the_command_that_starts_it(tmp_path: Path, web: str) -> None:
    result = _run_status(tmp_path, web)
    assert result.exit_code == 0, result.output
    out = _flat(result.output)
    assert "The site is stopped" in out
    assert "Start it with: dango remote repair" in out
    assert "still running or did not finish" not in out


def test_a_pending_guard_says_work_may_still_be_running(tmp_path: Path) -> None:
    """Restarting in the middle of a restore or push would interrupt it: say so first."""
    result = _run_status(tmp_path, "inactive", guard_pending=True)
    assert result.exit_code == 0, result.output
    out = _flat(result.output)
    assert "The site is stopped" in out
    assert "still running or did not finish" in out
    assert "dango remote repair" in out


@pytest.mark.parametrize("web", ["active", "activating"])
def test_a_running_or_starting_site_gets_no_stopped_notice(tmp_path: Path, web: str) -> None:
    result = _run_status(tmp_path, web)
    assert result.exit_code == 0, result.output
    assert "The site is stopped" not in _flat(result.output)


def test_an_inactive_unit_is_reported_as_inactive_not_missing() -> None:
    """`systemctl is-active` prints the state and exits 3 for an inactive unit."""

    def answer(command: str, timeout: int | None = None) -> CommandResult:
        if command.startswith("systemctl is-active dango-web"):
            return CommandResult(stdout="inactive\n", stderr="", exit_code=3)
        return CommandResult(stdout="active\n", stderr="", exit_code=0)

    ssh = MagicMock()
    ssh.exec_command.side_effect = answer
    web = next(s for s in _get_services(ssh) if s.name == "dango-web")
    assert web.status == "inactive"


def test_a_unit_that_does_not_exist_is_reported_as_not_found() -> None:
    """For a unit that does not exist, `systemctl is-active` prints "inactive" and exits 4."""

    def answer(command: str, timeout: int | None = None) -> CommandResult:
        if command.startswith("systemctl is-active caddy"):
            return CommandResult(stdout="inactive\n", stderr="", exit_code=4)
        return CommandResult(stdout="active\n", stderr="", exit_code=0)

    ssh = MagicMock()
    ssh.exec_command.side_effect = answer
    caddy = next(s for s in _get_services(ssh) if s.name == "caddy")
    assert caddy.status == "not-found"
